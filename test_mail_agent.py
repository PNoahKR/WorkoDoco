from contextlib import closing, redirect_stdout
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

from mail_agent import DemoMailbox, connect_pop3, list_messages, main, open_db, refresh_summaries, sync_mailbox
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


if __name__ == "__main__":
    unittest.main()
