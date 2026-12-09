from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from mail_agent import open_db, received_time
from mail_notifications import (
    KST, dispatch_due, make_webhook, open_outbox, queue_summaries, refresh_unsent_summaries,
    send_test_summary, set_server_baseline,
)


def local(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=KST)


class NotificationsTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(".mail-agent") / f"test-{uuid4().hex}.sqlite3"
        self.addCleanup(self.path.unlink, missing_ok=True)
        self.db = self.enterContext(closing(open_db(self.path)))
        self.send = Mock(return_value=(200, 0))

    def insert(self, uidl, seen, received=None, account="account"):
        with self.db:
            self.db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at, received_at)
                VALUES (?, ?, '', '', '', '', '', ?, ?, ?)
            """, (account, uidl, f"요약 {uidl}", seen.isoformat(),
                  received.isoformat() if received else None))

    def dispatch(self, now, db=None):
        return dispatch_due(db or self.db, "account", self.send, clock=lambda: now)

    def test_friday_boundary_weekend_and_monday_digest(self):
        open_outbox(self.db, "account")
        self.insert("금요일-업무", local(27, 18, 59))
        self.assertEqual(self.dispatch(local(27, 18, 59))["sent"], 1)
        self.assertIn("새 메일 요약", self.send.call_args.args[1])
        self.insert("금요일-야간", local(27, 19))
        self.insert("주말", local(28, 10))
        self.insert("월요일-이른", local(30, 7, 59))
        self.insert("월요일-업무", local(30, 8))
        for time in (local(27, 19), local(28, 12), local(30, 7, 59)):
            self.assertEqual(self.dispatch(time)["sent"], 0)
        self.assertEqual(self.dispatch(local(30, 8))["sent"], 2)
        digest, individual = [call.args[1] for call in self.send.call_args_list[-2:]]
        self.assertIn("아침 메일 요약 · 3건", digest)
        for uidl in ("금요일-야간", "주말", "월요일-이른"):
            self.assertIn(uidl, digest)
        self.assertIn("새 메일 요약\n요약 월요일-업무", individual)
        with closing(open_db(self.path)) as restarted:
            open_outbox(restarted, "account")
            self.assertEqual(self.dispatch(local(30, 8, 1), restarted)["sent"], 0)
        self.assertEqual(self.send.call_count, 3)

    def test_first_activation_excludes_old_rows_and_other_accounts(self):
        self.insert("기존", local(27, 18))
        open_outbox(self.db, "account")
        self.insert("다른계정", local(27, 19), account="other")
        self.insert("늦은폴링", local(30, 8, 2), received=local(30, 7, 59))
        self.assertEqual(self.dispatch(local(30, 8, 2))["sent"], 1)
        self.assertEqual(self.send.call_args.args[1], "아침 메일 요약 · 1건\n• 요약 늦은폴링")

    def test_retry_waits_until_work_hours_and_reuses_delivery_id(self):
        open_outbox(self.db, "account")
        first = local(27, 18, 59)
        self.insert("재시도", first)
        self.send.side_effect = [(429, 90), (204, 0)]
        self.assertEqual(self.dispatch(first)["retry"], 1)
        self.assertEqual(self.dispatch(first + timedelta(seconds=45))["sent"], 0)
        self.assertEqual(self.dispatch(first + timedelta(seconds=90))["sent"], 0)
        self.assertEqual(self.dispatch(local(30, 8))["sent"], 1)
        first_payload, second_payload = self.send.call_args_list
        self.assertEqual(first_payload, second_payload)

    def test_received_time_only_uses_matching_trace_host(self):
        trace = "from inbound.example by mx.company.example; Mon, 30 Nov 2026 07:59:00 +0900"
        self.assertEqual(received_time(trace, "mx.company.example", local(30, 8, 2)),
                         "2026-11-29T22:59:00+00:00")
        self.assertIsNone(received_time(trace, "other.company.example", local(30, 8, 2)))
        self.assertIsNone(received_time(trace, "mx.company.example", local(30, 7)))

    def test_webhook_requires_https(self):
        with self.assertRaises(ValueError):
            make_webhook("http://example.invalid")

    def test_flow_custom_webhook_uses_token_only_at_flow(self):
        url = "https://api.flow.team/webhook/stub/service"
        with self.assertRaises(ValueError):
            make_webhook(url)
        with patch("mail_notifications.http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = ""
            send = make_webhook(url, flow_token="test-token")
            self.assertEqual(send("id", "테스트 요약"), (200, 0))
            request = connect.return_value.request.call_args
            self.assertEqual(request.args, ("POST", "/webhook/stub/service"))
            self.assertEqual(request.kwargs["headers"]["x-flow-webhook-token"], "test-token")
            send = make_webhook("https://hooks.slack.com/services/test", flow_token="test-token")
            send("id", "테스트 요약")
            headers = connect.return_value.request.call_args.kwargs["headers"]
            self.assertNotIn("x-flow-webhook-token", headers)

    def test_manual_webhook_test_only_sends_one_exact_match(self):
        for uidl in ("old", "other", "test"):
            self.insert(uidl, local(30, 9))
        with self.db:
            self.db.execute("""
                UPDATE messages SET subject = '메일 에이전트 테스트', raw_message = X'31'
                WHERE uidl = 'test'
            """)
        args = self.db, "account", "메일 에이전트 테스트", self.send
        with self.assertRaises(ValueError):
            send_test_summary(*args, clock=lambda: local(30, 19))
        self.send.assert_not_called()
        self.assertEqual(send_test_summary(*args, clock=lambda: local(30, 9))["sent"], 1)
        self.assertEqual(send_test_summary(*args, clock=lambda: local(30, 9))["sent"], 0)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], "새 메일 요약\n요약 test")

    def test_manual_webhook_test_refuses_ambiguous_matches(self):
        self.insert("same-a", local(30, 9))
        self.insert("same-b", local(30, 9))
        with self.db:
            self.db.execute("UPDATE messages SET subject = '같은 제목', raw_message = X'31'")
        with self.assertRaisesRegex(ValueError, "여러 통"):
            send_test_summary(self.db, "account", "같은 제목", self.send, clock=lambda: local(30, 9))
        self.send.assert_not_called()

    def test_manual_test_explains_missing_or_legacy_mail(self):
        with self.assertRaisesRegex(ValueError, "sync를 먼저"):
            send_test_summary(self.db, "account", "아직 미수집", self.send, clock=lambda: local(30, 9))
        self.insert("old", local(30, 9))
        with self.db:
            self.db.execute("UPDATE messages SET subject = '이전 메일'")
        with self.assertRaisesRegex(ValueError, "원본 MIME"):
            send_test_summary(self.db, "account", "이전 메일", self.send, clock=lambda: local(30, 9))
        self.send.assert_not_called()

    def test_limited_digest_keeps_each_mail_in_a_message_under_the_limit(self):
        open_outbox(self.db, "account")
        for uidl in ("one", "two", "three"):
            self.insert(uidl, local(27, 19))
        with self.db:
            self.db.execute("UPDATE messages SET summary = summary || ?", ("일" * 250,))
        counts = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 8), text_limit=200)
        self.assertEqual(counts["sent"], 2)
        rendered = [call.args[1] for call in self.send.call_args_list]
        self.assertTrue(all(len(message) <= 200 for message in rendered))
        self.assertTrue(all(uidl in "\n".join(rendered) for uidl in ("one", "two", "three")))

    def test_new_only_skips_existing_local_and_server_mail_across_restart(self):
        self.insert("stored-before-start", local(27, 12))
        open_outbox(self.db, "account")
        self.assertTrue(set_server_baseline(self.db, "account", 1, ["server-before-start"]))
        self.insert("server-before-start", local(27, 18))
        self.insert("new-work-hours", local(27, 18))
        self.assertEqual(self.dispatch(local(27, 18))["sent"], 1)
        self.assertIn("new-work-hours", self.send.call_args.args[1])
        self.insert("new-after-hours", local(27, 19))
        self.assertEqual(self.dispatch(local(27, 19))["sent"], 0)
        with closing(open_db(self.path)) as restarted:
            open_outbox(restarted, "account")
            self.assertFalse(set_server_baseline(restarted, "account", 4, ["new-after-hours"]))
            self.assertEqual(self.dispatch(local(30, 8), restarted)["sent"], 1)
        self.assertEqual(self.send.call_args.args[1], "아침 메일 요약 · 1건\n• 요약 new-after-hours")
        self.assertEqual(self.send.call_count, 2)

    def test_work_format_cuts_over_once_without_rewriting_an_existing_job(self):
        open_outbox(self.db, "account")
        self.assertTrue(set_server_baseline(self.db, "account", 0, ["old"]))
        self.insert("already-stored", local(30, 9))
        queue_summaries(self.db, "account", local(30, 9))
        legacy = self.db.execute("SELECT id, text FROM notifications").fetchone()

        self.assertTrue(set_server_baseline(self.db, "account", 1, ["existing-server"], revision=1))
        self.assertFalse(set_server_baseline(self.db, "account", 5, ["later"], revision=1))
        self.insert("existing-server", local(30, 9))
        self.insert("later", local(30, 9))
        renderer = Mock(return_value="요청 · 검수자료 제출\n기한 · 금요일")
        queue_summaries(self.db, "account", local(30, 9), 200, render_mail=renderer)
        renderer.assert_called_once_with(3, 200)
        refresh_unsent_summaries(self.db)
        old = self.db.execute("SELECT text, status FROM notifications WHERE id = ?", (legacy["id"],)).fetchone()
        self.assertEqual(tuple(old), (legacy["text"], "skipped"))
        count = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 9),
                             text_limit=200, render_mail=renderer)
        self.assertEqual(count["sent"], 1)
        self.assertEqual(self.send.call_args.args[1], renderer.return_value)

    def test_kakao_digest_keeps_each_request_deadline_and_source_within_limit(self):
        open_outbox(self.db, "account")
        for uidl in ("one", "two", "three", "four"):
            self.insert(uidl, local(27, 19))

        def render(mail_id, limit):
            text = f"요청 · {mail_id}번 정산 자료 확인\n기한 · 금요일 15시까지\n출처 [1] · 정산 절차 · 7쪽"
            return text + ("가" * (limit - len(text)) if mail_id == 4 else "")

        counts = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 8),
                             text_limit=200, render_mail=render)
        self.assertEqual(counts["sent"], 2)
        messages = [call.args[1] for call in self.send.call_args_list]
        self.assertTrue(all(len(message) <= 200 for message in messages))
        for mail_id in (1, 2, 3, 4):
            self.assertTrue(any(f"요청 · {mail_id}번" in message for message in messages))
        self.assertEqual(sum(message.count("기한 · 금요일 15시까지") for message in messages), 4)
        self.assertEqual(sum(message.count("출처 [1] · 정산 절차 · 7쪽") for message in messages), 4)
