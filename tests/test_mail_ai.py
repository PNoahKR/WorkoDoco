from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mail_agent import kakao_mail_renderer, kakao_work_brief_options, load_settings, main, open_db
from mail_ai import SCHEMA, request_brief
from mail_notifications import dispatch_due, open_outbox


DR_BRIEF = {
    "evidence": "DR 전환 작업을 진행합니다.",
    "schedule": "한국 시간 12/10 01:00~05:00",
    "condition": "서비스 정지 및 시작 중 문제가 생길 때만 지원해 주세요.",
    "confirmation": "",
}


def seed_dr_preview(db_path):
    body = "\n".join((
        "DR 전환 안내를 전달합니다.",
        "-----Original Message-----",
        "Subject: DR 전환 지원",
        DR_BRIEF["evidence"],
        DR_BRIEF["schedule"],
        DR_BRIEF["condition"],
        "참여코드: fake-private",
    ))
    with closing(open_db(db_path)) as db, db:
        mail = db.execute("""
            INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                  body, summary, first_seen_at)
            VALUES ('test', 'ollama-dr', '', '김담당 <staff@example.invalid>', ?, '', ?, '', '')
            RETURNING id
        """, ("Fw: [가상고객] DR 전환 지원", body)).fetchone()
    return mail["id"]


class OllamaPreviewTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = scratch / "ollama.sqlite3"
        mail_id = seed_dr_preview(self.db_path)
        config = scratch / "preview.toml"
        config.write_text('[ai]\nprovider = "ollama"\nport = 11435\n', encoding="utf-8")
        self.args = ["mail-agent", "--db", str(self.db_path), "--config", str(config),
                     "preview", str(mail_id), "--kakao"]
        self.enterContext(patch.dict("os.environ", {"OPENAI_API_KEY": "fake-openai-key"}, clear=True))
        self.enterContext(patch("mail_agent.LOCAL_ENV", scratch / ".env"))
        self.openai = self.enterContext(patch("mail_ai.http.client.HTTPSConnection"))
        self.ollama = self.enterContext(patch("mail_ai.http.client.HTTPConnection"))
        self.response = self.ollama.return_value.getresponse.return_value

    def preview(self, *options):
        with (
            patch("sys.argv", [*self.args, *options]),
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()) as errors,
        ):
            self.assertEqual(main(), 0)
        return output.getvalue(), errors.getvalue()

    def respond(self, brief):
        self.response.status = 200
        self.response.read.return_value = json.dumps({
            "done": True, "done_reason": "stop", "message": {"content": json.dumps(brief)},
        }).encode()

    def run_automatic_send(self, *, digest=False, enabled=True):
        config = Path(self.args[4])
        with config.open("a", encoding="utf-8") as stream:
            stream.write(f'auto_send = {str(enabled).lower()}\n')
        now = datetime(2026, 12, 11, 2, tzinfo=timezone.utc)
        sent = []

        def send(_notification_id, text):
            sent.append(text)
            return 200, 0

        def worker(path, connection, account_id, settings, sender, interval, limit, **renderers):
            with closing(open_db(path)) as db:
                open_outbox(db, account_id)
                with db:
                    observed = now - timedelta(days=1) if digest else now
                    db.execute("UPDATE messages SET first_seen_at = ?", (observed.isoformat(),))
                    db.execute("UPDATE notification_accounts SET start_after = 0 WHERE account_id = ?", (account_id,))
                result = dispatch_due(
                    db, account_id, sender, clock=lambda: now, text_limit=limit, hold_uncertain=True,
                    render_mail=renderers["render_mail"], render_digest=renderers["render_digest"],
                )
                self.assertEqual(result["sent"], 1)
                self.assertEqual(db.execute("SELECT text FROM notifications").fetchone()["text"], sent[0])
                result = dispatch_due(
                    db, account_id, sender, clock=lambda: now, text_limit=limit, hold_uncertain=True,
                    render_mail=renderers["render_mail"], render_digest=renderers["render_digest"],
                )
                self.assertEqual(result["sent"], 0)

        def request_without_write_lock(*args, **kwargs):
            with closing(open_db(self.db_path)) as another:
                another.execute("PRAGMA busy_timeout = 0")
                another.execute("BEGIN IMMEDIATE")
                another.rollback()
            if digest:
                raise ConnectionRefusedError()

        self.ollama.return_value.request.side_effect = request_without_write_lock
        with (
            patch("sys.argv", [*self.args[:5], "run"]),
            patch("mail_agent.pop3_settings", return_value=((), "test")),
            patch("mail_agent.configured_sender", return_value=(send, 200)),
            patch("mail_agent.run_notifications", side_effect=worker),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(len(sent), 1)
        self.assertLessEqual(len(sent[0]), 200)
        return sent[0], output.getvalue()

    def assert_summary_history(self, source, reason, kind="individual"):
        with (
            patch("sys.argv", ["mail-agent", "--db", str(self.db_path), "notification-history"]),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(main(), 0)
        rows = json.loads(output.getvalue())["notifications"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["mail_id"], 1)
        self.assertEqual(rows[0]["kind"], kind)
        self.assertEqual(rows[0]["summary_source"], source)
        self.assertEqual(rows[0]["fallback_reason"], reason)

    def test_automatic_ollama_queues_and_delivers_verified_summary_once(self):
        self.respond(DR_BRIEF)
        text, logs = self.run_automatic_send()
        self.assertIn(DR_BRIEF["evidence"], text)
        self.assertIn("Ollama 요약 적용", logs)
        self.assert_summary_history("ollama", None)
        self.ollama.return_value.request.assert_called_once()
        self.openai.assert_not_called()

    def test_automatic_digest_uses_local_rules_when_ollama_is_unavailable(self):
        text, logs = self.run_automatic_send(digest=True)
        self.assertIn("아침 메일 요약 · 1건", text)
        self.assertIn("문제가 생길 때만 지원", text)
        self.assertIn("Ollama 대신 규칙 기반 알림 사용", logs)
        self.assert_summary_history("rules", "connection_error", "digest")
        self.ollama.return_value.request.assert_called_once()
        self.openai.assert_not_called()

    def test_automatic_send_does_not_call_ollama_when_disabled(self):
        text, _ = self.run_automatic_send(enabled=False)
        self.assert_summary_history("rules", "disabled")
        self.assertIn("문제가 생길 때만 지원", text)
        self.ollama.assert_not_called()

    def use_case(self, number):
        fixture = Path(__file__).with_name("fixtures") / "ollama-preview-cases.json"
        case = json.loads(fixture.read_text(encoding="utf-8"))[number - 1]
        with closing(open_db(self.db_path)) as db, db:
            db.execute("UPDATE messages SET subject = ?, body = ? WHERE id = 1",
                       (case["subject"], "\n".join(case["body"])))

    def test_ollama_preview_preserves_evidence_schedule_and_condition(self):
        baseline, _ = self.preview()
        self.ollama.assert_not_called()
        self.respond(DR_BRIEF)
        preview, errors = self.preview("--ai")

        self.assertEqual(errors, "")
        card, _, evidence = preview.partition("\n\nAI 요약 원문 근거\n")
        for field in ("evidence", "schedule", "condition"):
            self.assertIn(DR_BRIEF[field], card)
        self.assertIn(DR_BRIEF["evidence"], evidence)
        self.assertTrue(preview.endswith(baseline.partition("\n")[2]))
        self.ollama.assert_called_once_with("127.0.0.1", 11435, timeout=90)
        method, path, body, headers = self.ollama.return_value.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/chat"))
        self.assertNotIn("Authorization", headers)
        payload = json.loads(body)
        self.assertEqual(payload["model"], "qwen3.5:2b")
        schema = payload["format"]
        self.assertEqual(schema["required"], SCHEMA["required"][1:])
        self.assertNotIn("summary", schema["properties"])
        quotes = [DR_BRIEF[field] for field in ("evidence", "schedule", "condition")]
        self.assertEqual(schema["properties"]["evidence"]["enum"], quotes)
        for field in ("schedule", "condition", "confirmation"):
            self.assertEqual(schema["properties"][field]["enum"], ["", *quotes])
        self.assertFalse(payload["stream"])
        self.assertFalse(payload["think"])
        self.assertNotIn("fake-private", payload["messages"][-1]["content"])
        self.openai.assert_not_called()

    def test_ollama_preserves_all_parts_of_a_multiline_schedule(self):
        self.use_case(1)
        schedule = "작업 일정: 한국 시간 시작: 12월 15일 01:00 종료: 12월 15일 05:00"
        self.respond({**DR_BRIEF, "schedule": ""})
        preview, errors = self.preview("--ai")

        self.assertEqual(errors, "")
        card, _, evidence = preview.partition("\n\nAI 요약 원문 근거\n")
        self.assertIn(schedule, card)
        self.assertIn(DR_BRIEF["condition"], card)
        self.assertIn(DR_BRIEF["evidence"], evidence)
        fields = json.loads(self.ollama.return_value.request.call_args.args[2])["format"]["properties"]
        self.assertIn(schedule, fields["schedule"]["enum"])
        self.assertNotIn("시작: 12월 15일 01:00", fields["schedule"]["enum"])

    def test_ollama_chooses_publication_fact_for_an_announcement(self):
        self.use_case(3)
        publication = "업무 자료실에 검수 체크리스트 개정본을 게시했습니다."
        self.respond({"evidence": publication, "schedule": "", "condition": "", "confirmation": ""})
        preview, errors = self.preview("--ai")

        self.assertEqual(errors, "")
        self.assertIn(f"- {publication}", preview.partition("\n\nAI 요약 원문 근거\n")[0])
        fields = json.loads(self.ollama.return_value.request.call_args.args[2])["format"]["properties"]
        self.assertEqual(fields["evidence"]["enum"], [publication])

    def test_ollama_errors_keep_the_rule_based_preview(self):
        baseline, _ = self.preview()
        for failure in ("offline", "http", "invalid_json", "ungrounded_schedule", "ungrounded_condition"):
            with self.subTest(failure=failure):
                self.respond(DR_BRIEF)
                self.ollama.return_value.request.side_effect = None
                if failure == "offline":
                    self.ollama.return_value.request.side_effect = ConnectionRefusedError()
                elif failure == "http":
                    self.response.status = 503
                elif failure == "invalid_json":
                    self.response.read.return_value = b"not JSON"
                elif failure == "ungrounded_schedule":
                    self.respond({**DR_BRIEF, "schedule": "한국 시간 12/11 01:00~05:00"})
                else:
                    self.respond({**DR_BRIEF, "condition": "지원팀이 상시 대기해야 합니다."})

                preview, errors = self.preview("--ai")
                self.assertEqual(preview, baseline)
                self.assertIn("기존 미리보기를 표시합니다.", errors)
        self.openai.assert_not_called()

    def test_work_brief_preview_matches_notification_and_marks_exact_repeat(self):
        with closing(open_db(self.db_path)) as db, db:
            for uidl, body in (("request", "검수자료를 제출해 주세요.\n회신 기한: 금요일 15:00"),
                               ("repeat", "검수자료를 제출해 주세요.\n회신 기한: 금요일 15:00"),
                               ("updated", "검수자료를 제출해 주세요.\n회신 기한: 금요일 16:00")):
                db.execute("""
                    INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                          body, summary, first_seen_at)
                    VALUES ('test', ?, '', '가상 담당자', '검수자료 요청', '', ?, '', '')
                """, (uidl, body))
        self.args[self.args.index("preview") + 1] = "3"
        self.respond({"summary": "검수자료 제출 요청이 들어왔습니다.", "action": 1, "evidence": [1]})
        preview, errors = self.preview("--work-brief")
        card = preview.split("\n\nAI 요약 원문 근거", 1)[0]
        self.assertEqual(errors, "")
        self.assertIn("검수자료 제출 요청이 들어왔습니다.", card)
        self.assertIn("조치 요청(담당 확인) · 검수자료를 제출해 주세요.", card)
        self.assertIn("기한 · 금요일 15:00", card)
        self.assertIn("동일 본문 · #2", card)
        self.assertTrue(card.endswith("메일 #3"))
        self.assertLessEqual(len(card), 200)
        renderer = kakao_mail_renderer(
            self.db_path, None,
            work_brief_options=kakao_work_brief_options({"MAIL_AI_PROVIDER": "ollama", "KAKAO_WORK_BRIEF": True}),
        )
        self.assertEqual(renderer(3, 200), card)
        self.assertNotIn("동일 본문", renderer(4, 200))

        self.response.status = 503
        self.assertEqual(renderer(3, 200), kakao_mail_renderer(self.db_path, None)(3, 200))
        self.openai.assert_not_called()


class MailAIPreviewTest(unittest.TestCase):
    def test_opt_in_compares_model_and_local_previews(self):
        with TemporaryDirectory() as scratch:
            db = str(Path(scratch) / "demo.sqlite3")
            dotenv = Path(scratch) / ".env"
            dotenv.write_text('OPENAI_API_KEY="test-key"\nOPENAI_MODEL=test-model\n', encoding="utf-8")
            with patch("sys.argv", ["mail-agent", "--db", db, "demo"]), redirect_stdout(StringIO()):
                self.assertEqual(main(), 0)
            with (
                patch("sys.argv", ["mail-agent", "--db", db, "preview", "1", "--kakao", "--ai"]),
                patch.dict("os.environ", {}, clear=True),
                patch("mail_agent.LOCAL_CONFIG", Path(scratch) / "mail_agent.local.toml"),
                patch("mail_agent.LOCAL_ENV", dotenv),
                patch("mail_ai.http.client.HTTPSConnection") as connect,
                redirect_stdout(StringIO()) as output,
            ):
                self.respond(connect, {
                    "summary": "검수 체크리스트와 결과표를 준비합니다.",
                    "evidence": "검수 체크리스트와 테스트 결과표를 준비해 주세요.",
                    "schedule": "금요일 15시까지",
                    "condition": "",
                    "confirmation": "",
                })
                self.assertEqual(main(), 0)
                _, _, payload, headers = connect.return_value.request.call_args.args
                self.assertEqual(headers["Authorization"], "Bearer test-key")
                self.assertEqual(json.loads(payload)["model"], "test-model")

        preview = output.getvalue()
        self.assertIn("제목 · 검수자료 제출 요청\n내용\n- 검수 체크리스트와 결과표를 준비합니다.", preview)
        self.assertIn("- 금요일 15시까지", preview)
        self.assertIn("기존 발췌 미리보기", preview)
        self.assertIn("- 검수 체크리스트와 테스트 결과표를 준비해 주세요.", preview)

    def test_process_environment_takes_precedence_over_dotenv(self):
        with TemporaryDirectory() as scratch:
            dotenv = Path(scratch) / ".env"
            dotenv.write_text("OPENAI_API_KEY=file-key\nPOP3_PASSWORD=ignored\n", encoding="utf-8")
            with (
                patch("mail_agent.LOCAL_CONFIG", Path(scratch) / "mail_agent.local.toml"),
                patch("mail_agent.LOCAL_ENV", dotenv),
            ):
                settings = load_settings(environ={"OPENAI_API_KEY": "process-key"}, include_ai=True)

        self.assertEqual(settings["OPENAI_API_KEY"], "process-key")
        self.assertNotIn("POP3_PASSWORD", settings)

    def test_redacts_input_and_rejects_unsupported_schedule(self):
        with patch("mail_ai.http.client.HTTPSConnection") as connect:
            self.respond(connect, {
                "summary": "전환을 진행합니다.",
                "evidence": "전환 작업을 진행합니다.",
                "schedule": "월요일 20:00",
                "condition": "",
                "confirmation": "",
            })
            brief = request_brief([
                "전환 작업을 진행합니다.",
                "링크 https://example.invalid/private",
                "참여코드는 example-secret입니다.",
                "비밀번호:",
                "standalone-secret",
            ], "test-key", "test-model")

        _, path, payload, _ = connect.return_value.request.call_args.args
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(json.loads(payload)["input"], "전환 작업을 진행합니다.\n링크 [가림]")
        self.assertFalse(json.loads(payload)["store"])
        self.assertIsNone(brief)

    def test_missing_credentials_still_prints_local_preview(self):
        with TemporaryDirectory() as scratch:
            db = str(Path(scratch) / "demo.sqlite3")
            with patch("sys.argv", ["mail-agent", "--db", db, "demo"]), redirect_stdout(StringIO()):
                self.assertEqual(main(), 0)
            with (
                patch("sys.argv", ["mail-agent", "--db", db, "preview", "1", "--kakao", "--ai"]),
                patch.dict("os.environ", {"OPENAI_API_KEY": ""}, clear=True),
                patch("mail_agent.LOCAL_CONFIG", Path(scratch) / "mail_agent.local.toml"),
                redirect_stdout(StringIO()) as output,
                redirect_stderr(StringIO()) as errors,
            ):
                self.assertEqual(main(), 0)

        self.assertIn("기존 미리보기를 표시합니다.", errors.getvalue())
        self.assertIn("기한 · 금요일 15시까지", output.getvalue())

    @staticmethod
    def respond(connect, brief):
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(brief)}]}],
        }).encode()
