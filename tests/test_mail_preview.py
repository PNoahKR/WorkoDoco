from contextlib import closing
from email import policy
from email.message import EmailMessage
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mail_agent import open_db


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


if __name__ == "__main__":
    unittest.main()
