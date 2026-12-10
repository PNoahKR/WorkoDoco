from contextlib import closing, redirect_stdout
from datetime import datetime
from email import policy
from email.message import EmailMessage
from io import StringIO
import json
import os
from pathlib import Path
import poplib
import unittest
from unittest.mock import patch
from uuid import uuid4

from mail_agent import (
    DemoMailbox, configured_sender, connect_pop3, kakao_mail_renderer, list_messages, main, open_db,
    print_preview, refresh_summaries, refresh_work, sync_mailbox,
)
from mail_notifications import KST, dispatch_due, open_outbox
from mail_summary import summarize


class TestMailbox:
    def __init__(self, messages, failures=()):
        self.messages = messages
        self.failures = set(failures)
        self.retrieved = []

    def uidl(self):
        return b"+OK", [
            f"{number} {uidl}".encode("ascii")
            for number, (uidl, _) in self.messages.items()
        ], 0

    def retr(self, number):
        self.retrieved.append(number)
        if number in self.failures:
            raise poplib.error_proto("-ERR RETR failed")
        raw = self.messages[number][1]
        return b"+OK", raw.split(b"\r\n"), len(raw)


class MailAgentTest(unittest.TestCase):
    def setUp(self):
        self.db_path = Path(".mail-agent") / f"test-{uuid4().hex}.sqlite3"
        self.addCleanup(self.db_path.unlink, missing_ok=True)
        self.db = self.enterContext(closing(open_db(self.db_path)))
        self.sample = DemoMailbox().raw.rstrip(b"\r\n")

    def test_session_renumbering_does_not_retrieve_or_store_duplicate(self):
        first = TestMailbox({1: ("alpha", self.sample)})
        self.assertEqual(sync_mailbox(self.db, first, "a")["saved"], 1)
        with closing(open_db(self.db_path)) as reopened:
            second = TestMailbox({5: ("alpha", self.sample), 9: ("beta", self.sample)})
            counts = sync_mailbox(reopened, second, "a")
            self.assertEqual(counts, {"seen": 2, "saved": 1, "duplicates": 1})
            self.assertEqual(second.retrieved, [9])
            self.assertEqual(len(list_messages(reopened, "a", 10)), 2)
            self.assertIn("금요일 15시까지", list_messages(reopened, "a", 1)[0]["summary"])
            self.assertEqual(sync_mailbox(reopened, first, "b")["saved"], 1)

    def test_failed_retrieval_is_retried_without_reprocessing_prior_mail(self):
        mailbox = {1: ("alpha", self.sample), 2: ("beta", self.sample)}
        with self.assertRaises(poplib.error_proto):
            sync_mailbox(self.db, TestMailbox(mailbox, failures=[2]), "a")
        self.assertEqual(len(list_messages(self.db, "a", 10)), 1)
        retry = TestMailbox(mailbox)
        self.assertEqual(sync_mailbox(self.db, retry, "a")["saved"], 1)
        self.assertEqual(retry.retrieved, [2])

    def test_html_mail_summary_and_body_exclude_scripts_and_attachments(self):
        email = EmailMessage()
        email["Subject"] = "검수 일정"
        email.set_content("<style>css</style><script>hidden</script><p>수요일까지 제출</p>",
                          subtype="html")
        email.add_attachment(b"internal attachment", maintype="application",
                             subtype="octet-stream", filename="notes.dat")
        mailbox = TestMailbox({1: ("alpha", email.as_bytes(policy=policy.SMTP))})
        sync_mailbox(self.db, mailbox, "a")
        stored = self.db.execute("SELECT body, summary FROM messages").fetchone()
        self.assertEqual(stored["body"], "수요일까지 제출")
        self.assertEqual(stored["summary"], "검수 일정 — 수요일까지 제출")

    def test_inline_forward_prioritizes_original_request_and_deadline(self):
        body = (
            "자료 공유드립니다.\n홍길동 기술본부, 개발팀 책임매니저\nM 010.1234.5678\n"
            "-----Original Message-----\nFrom: qa@example.invalid\nSubject: 검수자료\n"
            "테스트 결과표와 검수 체크리스트를 제출해 주세요.\n기한: 12월 7일 월요일 15시까지\n"
            "감사합니다.\n홍길동 드림\n전화: +82 10 2468 2468"
        )
        result = summarize("Fw: 검수자료", body)
        self.assertIn("테스트 결과표와 검수 체크리스트를 제출해 주세요.", result)
        self.assertIn("12월 7일 월요일 15시까지", result)
        for excluded in ("공유드립니다", "홍길동", "1234", "2468", "qa@example.invalid"):
            self.assertNotIn(excluded, result)

    def test_attached_forward_keeps_exact_mime_and_excludes_phone_from_summary(self):
        original = EmailMessage()
        original["Subject"] = "검수자료"
        original.set_content("결과표를 12월 7일까지 제출해 주세요. 연락처 (02) 234-5678")
        forwarded = EmailMessage()
        forwarded["Subject"] = "Fw: 검수자료"
        forwarded.set_content("공유드립니다.\n")
        forwarded.add_attachment(original)
        raw = forwarded.as_bytes(policy=policy.SMTP).rstrip(b"\r\n")
        sync_mailbox(self.db, TestMailbox({1: ("alpha", raw)}), "a")
        row = self.db.execute("SELECT body, raw_message, summary FROM messages").fetchone()
        self.assertEqual(row["body"], "공유드립니다.")
        self.assertEqual(row["raw_message"], raw + b"\r\n")
        self.assertIn("결과표를 12월 7일까지 제출해 주세요.", row["summary"])
        self.assertNotIn("5678", row["summary"])
        work = self.db.execute("SELECT * FROM message_work").fetchone()
        self.assertEqual(json.loads(work["requests_json"]), ["결과표를 12월 7일까지 제출해 주세요."])
        self.assertEqual(json.loads(work["assignees_json"]), [])
        self.assertEqual(json.loads(work["deadlines_json"]), [
            {"value": "12월 7일까지", "sentence": "결과표를 12월 7일까지 제출해 주세요."},
        ])

    def test_standalone_deadline_is_saved_and_sent_in_automatic_kakao_notification(self):
        account = "test"
        request = "XTORM API 가이드 확인해 주세요"
        due = "금요일 15:00까지"
        workday = datetime(2026, 12, 9, 10, tzinfo=KST)
        mailbox = {}
        for number, body in enumerate((f"{request}\n{due}", request,
                                       f"{request}\n금요일 15:00까지 사무실 공사 예정입니다."), 1):
            message = EmailMessage()
            message["Subject"] = f"기한 추출 확인 {number}"
            message.set_content(body)
            mailbox[number] = (f"deadline-{number}", message.as_bytes(policy=policy.SMTP).rstrip(b"\r\n"))

        open_outbox(self.db, account)
        with patch("mail_agent.datetime", wraps=datetime) as mail_clock:
            mail_clock.now.return_value = workday
            self.assertEqual(sync_mailbox(self.db, TestMailbox(mailbox), account)["saved"], 3)
        rows = self.db.execute("SELECT requests_json, deadlines_json FROM message_work ORDER BY message_id")
        self.assertEqual([(json.loads(row[0]), json.loads(row[1])) for row in rows], [
            ([request], [{"value": due, "sentence": due}]), ([request], []), ([request], []),
        ])
        settings = {"MESSENGER_PROVIDER": "kakao", "KAKAO_REST_API_KEY": "fake",
                    "KAKAO_LINK_URL": "https://example.invalid"}
        with (
            patch("mail_kakao.KakaoAccount.access_token", return_value="fake"),
            patch("mail_kakao.post_form", return_value=(200, {"result_code": 0})) as post,
        ):
            send, limit = configured_sender(settings)
            counts = dispatch_due(self.db, account, send, clock=lambda: workday, text_limit=limit,
                                  render_mail=kakao_mail_renderer(self.db_path, None))
        self.assertEqual(counts["sent"], 3)
        texts = [json.loads(call.args[2]["template_object"])["text"] for call in post.call_args_list]
        self.assertTrue(all(f"내용\n- {request}" in text for text in texts))
        self.assertEqual(sum(f"기한 · {due}" in text for text in texts), 1)
        self.assertTrue(all("기한 · 명시 없음" not in text for text in texts))

    def test_refresh_work_stores_explicit_values_and_preserves_source_mail(self):
        with self.db:
            self.db.executemany("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at)
                VALUES ('test', ?, '', 'example@example.invalid', 'Re: 검수', '2026-12-09', ?, '', '')
            """, [
                ("explicit", "검수자료를 금요일 15시까지 제출해 주세요.\n담당자: 김유진\n"
                             "> 담당자: 이전 담당자\n> 목요일까지 회신해 주세요."),
                ("unspecified", "검수자료를 확인해 주세요.\n담당자: 미정입니다.\n기한: 별도 안내 예정"),
            ])
        original = self.db.execute("SELECT * FROM messages ORDER BY id").fetchall()
        self.assertEqual(refresh_work(self.db), {"reviewed": 2, "updated": 2})
        stored = self.db.execute("SELECT * FROM message_work ORDER BY message_id").fetchall()
        self.assertEqual(json.loads(stored[0]["assignees_json"]),
                         [{"value": "김유진", "sentence": "담당자: 김유진"}])
        self.assertEqual(json.loads(stored[0]["deadlines_json"]), [
            {"value": "금요일 15시까지", "sentence": "검수자료를 금요일 15시까지 제출해 주세요."},
        ])
        self.assertEqual(json.loads(stored[1]["assignees_json"]), [])
        self.assertEqual(json.loads(stored[1]["deadlines_json"]), [])
        self.assertEqual(refresh_work(self.db), {"reviewed": 2, "updated": 0})
        self.assertEqual(self.db.execute("SELECT * FROM messages ORDER BY id").fetchall(), original)
        output = StringIO()
        with patch("mail_agent.work_from_saved_mail", side_effect=AssertionError), redirect_stdout(output):
            print_preview(self.db_path, 1, None, 3)
        self.assertIn("김유진 · 근거: 담당자: 김유진", output.getvalue())
        self.assertNotIn("이전 담당자", output.getvalue())

    def test_ingest_rolls_back_when_work_storage_fails(self):
        mailbox = TestMailbox({1: ("first", self.sample)})
        with patch("mail_agent.save_work", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            sync_mailbox(self.db, mailbox, "a")
        self.assertEqual(self.db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(sync_mailbox(self.db, mailbox, "a")["saved"], 1)
        self.assertEqual(sync_mailbox(self.db, mailbox, "a")["duplicates"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM message_work").fetchone()[0], 1)

    def test_refresh_uses_legacy_body_and_preserves_original_and_metadata(self):
        raw = self.sample
        sync_mailbox(self.db, TestMailbox({1: ("legacy", raw), 2: ("new", raw)}), "a")
        with self.db:
            self.db.execute("UPDATE messages SET raw_message = NULL WHERE uidl = 'legacy'")
            self.db.execute("UPDATE messages SET summary = 'old'")
        query = "SELECT id, uidl, body, raw_message, first_seen_at FROM messages ORDER BY id"
        before = self.db.execute(query).fetchall()
        self.assertEqual(refresh_summaries(self.db),
                         {"reviewed": 2, "updated": 2, "from_saved_body": 1, "from_original": 1})
        self.assertEqual(self.db.execute(query).fetchall(), before)
        self.assertEqual(refresh_summaries(self.db)["updated"], 0)

    def test_plain_reply_does_not_treat_older_quoted_request_as_current(self):
        result = summarize("Re: 검수 요청", "자료 확인했습니다.\n> 12월 7일까지 제출해 주세요.")
        self.assertIn("자료 확인했습니다.", result)
        self.assertNotIn("12월 7일", result)

    def test_pop3_login_verifies_certificate_and_never_deletes(self):
        with patch("mail_agent.poplib.POP3_SSL") as connect:
            with connect_pop3("mail.example.invalid", 995, "tester", "secret"):
                pass
            self.assertTrue(connect.call_args.kwargs["context"].check_hostname)
            client = connect.return_value
            client.user.assert_called_once_with("tester")
            client.pass_.assert_called_once_with("secret")
            client.quit.assert_called_once()
            client.dele.assert_not_called()
            client.close.assert_called_once()

    def test_check_reads_config_and_only_queries_message_ids(self):
        config = self.db_path.with_suffix(".toml")
        self.addCleanup(config.unlink, missing_ok=True)
        config.write_text('[pop3]\nhost = "pop.example.invalid"\nport = 1995\nusername = "tester"\n',
                          encoding="utf-8")
        unused_db = self.db_path.with_suffix(".unused.sqlite3")
        stdout = StringIO()
        command = ["mail_agent.py", "--config", str(config), "--db", str(unused_db), "check"]
        with (
            patch("sys.argv", command),
            patch.dict(os.environ, {"POP3_PASSWORD": "test-secret", "POP3_USER": "override"}, clear=True),
            patch("mail_agent.ssl.create_default_context"),
            patch("mail_agent.poplib.POP3_SSL") as connect,
            redirect_stdout(stdout),
        ):
            client = connect.return_value
            client.uidl.return_value = (b"+OK", [b"1 one", b"2 two"], 0)
            self.assertEqual(main(), 0)
            self.assertEqual(connect.call_args.args, ("pop.example.invalid", 1995))
            client.user.assert_called_once_with("override")
            client.retr.assert_not_called()
            client.dele.assert_not_called()
        self.assertEqual(json.loads(stdout.getvalue()), {"connected": True, "visible_messages": 2})
        self.assertFalse(unused_db.exists())

    def test_check_uses_dotenv_pop3_password_with_process_override(self):
        dotenv = self.db_path.with_suffix(".env")
        self.addCleanup(dotenv.unlink, missing_ok=True)
        dotenv.write_text('POP3_PASSWORD="fake#secret=one"\nPOP3_USER=ignored\n', encoding="utf-8")
        config = self.db_path.with_suffix(".toml")
        self.addCleanup(config.unlink, missing_ok=True)
        config.write_text('[pop3]\nhost = "pop.example.invalid"\nusername = "test-user"\n', encoding="utf-8")
        command = ["mail_agent.py", "--config", str(config), "check"]
        for environ, expected in (({}, "fake#secret=one"), ({"POP3_PASSWORD": "process-only"}, "process-only")):
            with (
                self.subTest(process_override=bool(environ)),
                patch.dict(os.environ, environ, clear=True),
                patch("sys.argv", command),
                patch("mail_agent.LOCAL_ENV", dotenv),
                patch("mail_agent.ssl.create_default_context"),
                patch("mail_agent.poplib.POP3_SSL") as connect,
                redirect_stdout(StringIO()),
            ):
                client = connect.return_value
                client.uidl.return_value = (b"+OK", [], 0)
                self.assertEqual(main(), 0)
                client.user.assert_called_once_with("test-user")
                client.pass_.assert_called_once_with(expected)


if __name__ == "__main__":
    unittest.main()
