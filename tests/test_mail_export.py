from contextlib import closing
from email import policy
from email.message import EmailMessage
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mail_agent import open_db


CLI = Path(__file__).resolve().parents[1] / "mail_agent.py"


class MailExportTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.folder / "mail.sqlite3"

    def run_cli(self, *args):
        env = os.environ.copy()
        env.pop("MAIL_WORK_ROOT", None)
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), "--db", str(self.db_path), *args],
            cwd=self.folder, env=env, capture_output=True, encoding="utf-8", check=False,
        )

    def save(self, *args):
        result = self.run_cli("save-work", "1", "QA-42", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def store_mail(self):
        message = EmailMessage()
        message["From"] = "tester@example.invalid"
        message["Subject"] = "검수자료 체크리스트"
        message["Date"] = "Wed, 09 Dec 2026 15:30:00 +0900"
        body = "검수자료 체크리스트를 작성해 주세요."
        message.set_content(body)
        message.add_attachment(b"\0\r\n\xff", maintype="application", subtype="octet-stream", filename="sample.bin")
        raw = message.as_bytes(policy=policy.SMTP)
        with closing(open_db(self.db_path)) as db, db:
            db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at, received_at, raw_message)
                VALUES ('demo', 'one', '', ?, ?, ?, ?, '', '2026-12-09T07:00:00+00:00',
                        '2026-12-09T06:40:00+00:00', ?)
            """, (message["From"], message["Subject"], message["Date"], body, raw))
        return raw

    def test_export_preserves_mime_and_is_safe_to_repeat(self):
        raw = self.store_mail()
        original_db = self.db_path.read_bytes()
        result = self.save()
        eml = Path(result["eml"])
        text = Path(result["text"])
        self.assertEqual(eml.read_bytes(), raw)
        exported_text = text.read_text(encoding="utf-8")
        for expected in ("tester@example.invalid", "검수자료 체크리스트", "2026-12-09T06:40:00+00:00",
                         "+0900", "검수자료 체크리스트를 작성해 주세요."):
            self.assertIn(expected, exported_text)

        self.assertEqual(self.save(), result)
        self.assertEqual(sorted(p.name for p in eml.parent.iterdir()), ["message.eml", "message.txt"])
        eml.unlink()
        self.assertEqual(self.save(), result)
        self.assertEqual(eml.read_bytes(), raw)
        text.write_text("Existing notes", encoding="utf-8")
        self.assertNotEqual(self.run_cli("save-work", "1", "QA-42").returncode, 0)
        self.assertEqual(text.read_text(encoding="utf-8"), "Existing notes")
        self.assertEqual(self.db_path.read_bytes(), original_db)

    def test_legacy_row_exports_only_text_to_configured_work_root(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""
                CREATE TABLE messages (id INTEGER PRIMARY KEY, sender TEXT, subject TEXT, date_header TEXT,
                                       first_seen_at TEXT, body TEXT, summary TEXT)
            """)
            db.execute("INSERT INTO messages VALUES (1, '', '이전 메일', '', '2026-12-08T03:00:00Z', '본문', '')")
        (self.folder / "mail_agent.local.toml").write_text('[work]\nroot = "team-work"\n', encoding="utf-8")

        result = self.save()

        self.assertIsNone(result["eml"])
        self.assertEqual(Path(result["work_folder"]), (self.folder / "team-work" / "work-QA-42").resolve())
        text = Path(result["text"])
        self.assertIn("2026-12-08T03:00:00Z", text.read_text(encoding="utf-8"))
        self.assertEqual(list(text.parent.iterdir()), [text])

    def test_toml_root_preserves_original_mail_and_selected_document_versions(self):
        raw = self.store_mail()
        docs = self.folder / "업무 문서"
        docs.mkdir()
        root = self.folder / "업무 보관"
        (self.folder / "mail_agent.local.toml").write_text(
            f"[rag]\ndocuments_dir = '{docs.as_posix()}'\n\n[work]\nroot = '{root.as_posix()}'\n",
            encoding="utf-8",
        )
        selected = docs / "검수자료 체크리스트.md"
        other = docs / "검수자료 양식.md"
        original = "검수자료 체크리스트 항목은 테스트 결과표입니다.".encode("utf-8")
        selected.write_bytes(original)
        other.write_text("검수자료 체크리스트 양식에는 검수 일자를 적습니다.", encoding="utf-8")

        reference = self.save("--reference", str(selected))["documents"][0]
        self.assertIsNone(reference["copy"])
        metadata = json.loads(Path(reference["reference"]).read_text(encoding="utf-8"))
        self.assertEqual(metadata["mail_id"], 1)
        self.assertEqual(metadata["source_path"], str(selected.resolve()))
        self.assertEqual(metadata["file_name"], selected.name)
        self.assertEqual(metadata["sha256"], sha256(original).hexdigest())
        self.assertIn("구간 1", metadata["location"])
        self.assertNotIn(other.name, str(metadata))

        result = self.save("--copy", str(selected))
        work_folder = root.resolve() / "work-QA-42"
        mail_folder = work_folder / "mail-1"
        self.assertEqual(Path(result["work_folder"]), work_folder)
        self.assertEqual(Path(result["eml"]), mail_folder / "message.eml")
        self.assertEqual(Path(result["eml"]).read_bytes(), raw)
        self.assertEqual(Path(result["text"]), mail_folder / "message.txt")
        self.assertFalse((self.folder / ".mail-agent" / "work").exists())
        self.assertEqual(len(result["documents"]), 1)
        copy = result["documents"][0]
        self.assertEqual(copy["reference"], reference["reference"])
        self.assertTrue(Path(copy["reference"]).is_relative_to(mail_folder / "references"))
        copy_path = mail_folder / "documents" / sha256(original).hexdigest() / selected.name
        self.assertEqual(Path(copy["copy"]), copy_path)
        self.assertEqual(copy_path.read_bytes(), original)
        self.assertEqual(list((mail_folder / "documents").rglob("*.md")), [copy_path])
        self.assertEqual(self.save("--copy", str(selected)), result)
        version = "검수자료 체크리스트에는 검수 승인서도 첨부합니다.".encode("utf-8")
        selected.write_bytes(version)
        updated = self.save("--copy", str(selected))["documents"][0]
        self.assertNotEqual(updated["reference"], reference["reference"])
        self.assertEqual(Path(updated["copy"]).read_bytes(), version)
        self.assertEqual(Path(copy["copy"]).read_bytes(), original)

    def test_invalid_selection_and_work_id_leave_no_export(self):
        self.store_mail()
        docs = self.folder / "docs"
        docs.mkdir()
        outside = self.folder / "outside.md"
        outside.write_text("검수자료 체크리스트 제출 방법입니다.", encoding="utf-8")
        root = self.folder / "exports"
        invalid = self.run_cli("save-work", "1", "QA-42", "--work-root", str(root),
                               "--docs", str(docs), "--copy", str(outside))
        self.assertNotEqual(invalid.returncode, 0)
        traversal = self.run_cli("save-work", "1", "../outside", "--work-root", str(root))
        self.assertNotEqual(traversal.returncode, 0)
        self.assertFalse(root.exists())
