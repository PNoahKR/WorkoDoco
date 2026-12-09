from contextlib import closing, redirect_stdout
from datetime import datetime
from email import policy
from email.message import EmailMessage
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mail_agent import kakao_preview_text, main, open_db
from mail_notifications import KST, send_test_summary
from mail_search import Hit, Source
from mail_summary import Evidence, WorkDetails


CLI = Path(__file__).resolve().parents[1] / "mail_agent.py"


class MailPreviewTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.folder / "mail.sqlite3"

    def preview(self, *args):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), "--db", str(self.db_path), "preview", "1", *args],
            cwd=self.folder, capture_output=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_old_mail_database_returns_current_request_and_matching_document(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, uidl TEXT NOT NULL,
                    message_id TEXT NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,
                    date_header TEXT NOT NULL, body TEXT NOT NULL, summary TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL, UNIQUE (account_id, uidl)
                )
            """)
            db.execute("INSERT INTO messages VALUES (1, 'test', 'one', '', '', ?, '', ?, '', '')", (
                "Re: 검수자료 체크리스트",
                "요청: 검수자료 체크리스트 작성\n담당자: 김유진\n금요일 15:00까지 회신해 주세요.\n"
                "> 12월 7일까지 이전 정산표를 제출해 주세요.",
            ))
        docs = self.folder / "업무 문서"
        docs.mkdir()
        matching = docs / "검수자료 체크리스트.md"
        matching.write_text("검수자료 체크리스트 항목은 테스트 결과표입니다.", encoding="utf-8")
        unrelated = docs / "회의 체크리스트.md"
        unrelated.write_text("회의 체크리스트 항목은 참석자 명단입니다.", encoding="utf-8")
        before = self.db_path.read_bytes()

        output = self.preview("--docs", str(docs))

        self.assertIn("요청: 검수자료 체크리스트 작성", output)
        self.assertIn("김유진", output)
        self.assertIn("금요일 15:00까지 · 근거: 금요일 15:00까지 회신해 주세요.", output)
        self.assertIn(str(matching.resolve()), output)
        self.assertIn("문서 본문 구간 1", output)
        self.assertIn("테스트 결과표입니다.", output)
        self.assertNotIn(unrelated.name, output)
        self.assertNotIn("이전 정산표", output)
        self.assertEqual(self.db_path.read_bytes(), before)

        kakao = self.preview("--docs", str(docs), "--kakao")
        headline, body_and_sources = kakao.split("\n", 1)
        message, sources = body_and_sources.split("\n\n출처 상세\n", 1)
        self.assertIn(f"({len(message)}/200자)", headline)
        self.assertIn("내용\n- 검수자료 체크리스트 작성", message)
        self.assertIn("기한 · 금요일 15:00까지", message)
        self.assertTrue(message.endswith("메일 #1"))
        self.assertIn("출처 [1] · 검수자료 체크리스트", message)
        self.assertIn(str(matching.resolve()), sources)
        self.assertIn("테스트 결과표입니다.", sources)
        self.assertNotIn(unrelated.name, kakao)
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_attached_forward_uses_original_request(self):
        original = EmailMessage()
        original["Subject"] = "문서 검토"
        original.set_content("개편 제안서를 검토해 주세요.\n기한: 미정입니다.")
        forward = EmailMessage()
        forward["Subject"] = "Fw: 문서 검토"
        forward.set_content("자료 공유드립니다.")
        forward.add_attachment(original)
        with closing(open_db(self.db_path)) as db, db:
            db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at, raw_message)
                VALUES ('test', 'one', '', '', ?, '', ?, '', '', ?)
            """, (forward["Subject"], "자료 공유드립니다.", forward.as_bytes(policy=policy.SMTP)))

        output = self.preview()

        self.assertIn("개편 제안서를 검토해 주세요.", output)
        self.assertIn("기한\n  명시된 내용 없음", output)
        self.assertNotIn("자료 공유드립니다.", output)

    def test_kakao_length_keeps_deadline_and_mail_id_when_request_is_long(self):
        source = Source("문서", "검수자료 확인 절차 " * 16, Path("검수자료.pdf"))
        hit = Hit(source, "7쪽 구간 2", "검수자료 작성 단계입니다.")
        details = WorkDetails(
            ("Subject: 오래된 전달 내용", "검수자료 양식을 작성한 뒤 " * 40 + "제출해 주세요."),
            (),
            (Evidence("다음 주 금요일 17:00까지", "다음 주 금요일 17:00까지 회신해 주세요."),),
        )
        mail = {"id": 1, "sender": "QA", "subject": "검수자료", "body": "", "raw_message": None}
        message, _ = kakao_preview_text(mail, details, [hit])
        self.assertLessEqual(len(message), 200)
        self.assertIn("내용\n- 검수자료", message)
        self.assertIn("기한 · 다음 주 금요일 17:00까지", message)
        self.assertTrue(message.endswith("메일 #1"))

    def test_forwarded_dr_schedule_preserves_korean_window_and_support_condition(self):
        with closing(open_db(self.db_path)) as db, db:
            db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at)
                VALUES ('test', 'one', '', '김담당 <staff@example.invalid>', ?, '', ?, '', '')
            """, ("Fw: [가상고객] DR 전환 지원", """고객사 공지 공유드립니다.
-----Original Message-----
Subject: DR 전환 지원
폴란드
12월 9일(수) 17:00
12월 9일(수) 21:00
한국
12월 10일(목) 01:00
12월 10일(목) 05:00
각 S/W의 서비스 정지 및 시작 중 문제가 생길 수 있습니다.
엔지니어는 단톡방에 참여하시어 문제가 발생했을 경우에만 지원을 부탁드립니다.
사전 준비를 위해 참여는 지금부터 부탁드립니다.
참여코드: fake-private
"""))

        output = self.preview("--kakao")
        message = output.split("\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(message.splitlines(), [
            "보낸 사람 · 김담당", "제목 · [가상고객] DR 전환 지원", "내용",
            "- 12/10 01:00~05:00 (한국 시간) DR 전환 작업 예정.",
            "- 담당 엔지니어 오픈채팅방 사전 입장 요청. 서비스 정지·시작 중 문제가 생길 때만 지원.",
            "메일 #1",
        ])
        self.assertLessEqual(len(message), 200)

    def test_kakao_test_notification_sends_preview_text_for_one_fresh_mail(self):
        docs = self.folder / "docs"
        docs.mkdir()
        (docs / "검수자료 체크리스트.md").write_text(
            "검수자료 체크리스트에는 테스트 결과표를 첨부합니다.", encoding="utf-8")
        (docs / "검수자료 체크리스트 예전판.md").write_text(
            "회의 시간과 참석자 명단을 확인합니다.", encoding="utf-8")
        message = EmailMessage()
        message["Subject"] = "[테스트] 검수자료 체크리스트"
        message.set_content("검수자료 체크리스트를 제출해 주세요.\n기한: 금요일 15:00까지")
        account_id = json.dumps(["pop.example.invalid", 995, "test"])
        with closing(open_db(self.db_path)) as db, db:
            db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at, raw_message)
                VALUES (?, 'test', '', '', ?, '', ?, '', '', ?)
            """, (account_id, message["Subject"], message.get_content(), message.as_bytes()))
        preview = self.preview("--kakao", "--docs", str(docs))
        expected = preview.split("\n", 1)[1].split("\n\n출처 상세", 1)[0]
        settings = {"POP3_HOST": "pop.example.invalid", "POP3_USER": "test",
                    "MESSENGER_PROVIDER": "kakao", "KAKAO_REST_API_KEY": "fake",
                    "KAKAO_LINK_URL": "https://example.invalid"}
        fixed_clock = lambda: datetime(2026, 12, 9, 10, tzinfo=KST)

        def dispatch(db, account, subject, send, **options):
            return send_test_summary(db, account, subject, send, clock=fixed_clock, **options)

        args = ["mail_agent.py", "--db", str(self.db_path), "test-notification",
                "--subject", str(message["Subject"]), "--docs", str(docs), "--after-id"]
        with (
            patch("mail_agent.load_settings", return_value=settings),
            patch("mail_agent.send_test_summary", side_effect=dispatch),
            patch("mail_kakao.KakaoAccount.access_token", return_value="fake"),
            patch("mail_kakao.post_form", return_value=(200, {"result_code": 0})) as post,
        ):
            with patch("sys.argv", [*args, "1"]), self.assertRaises(SystemExit):
                main()
            post.assert_not_called()
            with patch("sys.argv", [*args, "0"]), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(), 0)
                self.assertEqual(main(), 0)
            self.assertIn('"already_sent": true', output.getvalue())
            post.assert_called_once()
            payload = json.loads(post.call_args.args[2]["template_object"])
            self.assertEqual(payload["text"], expected)
            self.assertIn("출처 [1] · 검수자료 체크리스트", payload["text"])
            self.assertNotIn("예전판", payload["text"])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'notifications'").fetchone())


if __name__ == "__main__":
    unittest.main()
