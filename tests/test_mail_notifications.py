from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from http.client import RemoteDisconnected
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from mail_agent import DemoMailbox, kakao_digest_renderer, kakao_mail_renderer, main, open_db, received_time, run_notifications, sync_mailbox
from mail_kakao import TEXT_LIMIT, make_kakao_sender
from mail_notifications import (
    KST, RenderedSummary, dispatch_due, list_summary_history, make_webhook, open_outbox, queue_summaries, refresh_unsent_summaries,
    send_test_summary, set_server_baseline,
)


def local(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=KST)


class NotificationsTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "mail.sqlite3"
        self.db = self.enterContext(closing(open_db(self.path)))
        self.send = Mock(return_value=(200, 0))

    def insert(self, uidl, seen, received=None, account="account", *, subject="", body=""):
        with self.db:
            cursor = self.db.execute("""
                INSERT INTO messages (account_id, uidl, message_id, sender, subject, date_header,
                                      body, summary, first_seen_at, received_at)
                VALUES (?, ?, '', 'team@example.com', ?, '', ?, ?, ?, ?)
            """, (account, uidl, subject, body, f"요약 {uidl}", seen.isoformat(),
                  received.isoformat() if received else None))
            return cursor.lastrowid

    def dispatch(self, now, db=None):
        return dispatch_due(db or self.db, "account", self.send, clock=lambda: now)

    def test_worker_jsonl_links_mail_summary_and_delivery_without_payloads(self):
        open_outbox(self.db, "account")
        mail_id = self.insert("first", local(30, 9), body="private message body")
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        send = Mock(return_value=(429, 30))
        with (
            patch("mail_agent.Event", return_value=stop),
            patch("mail_agent.Thread"),
            patch("mail_agent.dispatch_due", side_effect=lambda *args, **kwargs: dispatch_due(
                *args, **kwargs, clock=lambda: local(30, 9))),
            redirect_stdout(StringIO()),
        ):
            run_notifications(
                self.path, ("mail.example.invalid", 995, "secret-user", "secret-pass"),
                "account", {"MESSENGER_PROVIDER": "kakao"}, send, 120, TEXT_LIMIT,
                render_mail=lambda *_: RenderedSummary("private notification", "rules", "timeout"),
            )

        path, = (self.path.parent / "logs").glob("*.jsonl")
        raw = path.read_text(encoding="utf-8")
        start, summary, attempt, result = map(json.loads, raw.splitlines())
        self.assertEqual(start["event"], "worker_started")
        self.assertEqual((summary["event"], summary["mail_id"], summary["fallback_reason"]),
                         ("summary_selected", mail_id, "timeout"))
        self.assertEqual((attempt["event"], attempt["mail_ids"], attempt["attempt"]),
                         ("send_attempt", [mail_id], 1))
        self.assertEqual((result["event"], result["status"], result["status_code"]), ("send_result", "pending", 429))
        self.assertEqual(summary["notification_id"], attempt["notification_id"])
        self.assertEqual(attempt["notification_id"], result["notification_id"])
        for secret in ("private", "secret-user", "secret-pass", "mail.example.invalid"):
            self.assertNotIn(secret, raw)

    def test_worker_jsonl_records_collection_and_excludes_source_data(self):
        stop = Mock()
        stop.is_set.side_effect = [False, True, True]
        thread = Mock()

        def worker_thread(*, target, daemon):
            thread.start.side_effect = target
            return thread

        with (
            patch("mail_agent.Event", return_value=stop),
            patch("mail_agent.Thread", side_effect=worker_thread),
            patch("mail_agent.connect_pop3") as connect,
            redirect_stdout(StringIO()),
        ):
            connect.return_value.__enter__.return_value = DemoMailbox()
            run_notifications(self.path, (), "account", {}, self.send, 120)

        path, = (self.path.parent / "logs").glob("*.jsonl")
        raw = path.read_text(encoding="utf-8")
        _, saved, poll = map(json.loads, raw.splitlines())
        self.assertEqual((saved["event"], saved["mail_id"]), ("mail_saved", 1))
        self.assertEqual((poll["event"], poll["status"], poll["seen"], poll["saved"]), ("pop3_poll", "ok", 1, 1))
        self.assertEqual(poll["poll_id"], saved["poll_id"])
        self.assertGreaterEqual(poll["duration_ms"], 0)
        self.assertNotIn("qa@example.invalid", raw)

    def test_mixed_digest_keeps_each_mails_summary_source(self):
        open_outbox(self.db, "account")
        first = self.insert("first", local(27, 19))
        second = self.insert("second", local(28, 10))
        rendered = {
            first: RenderedSummary("첫 메일 Ollama 요약", "ollama"),
            second: RenderedSummary("둘째 메일 규칙 요약", "rules", "timeout"),
        }

        counts = dispatch_due(
            self.db, "account", self.send, clock=lambda: local(30, 8), text_limit=200,
            render_digest=lambda mail_id, _limit: rendered[mail_id],
        )

        self.assertEqual(counts["sent"], 1)
        self.assertIn("첫 메일 Ollama 요약", self.send.call_args.args[1])
        self.assertIn("둘째 메일 규칙 요약", self.send.call_args.args[1])
        history = list_summary_history(self.db, 10)
        self.assertEqual({row["notification_id"] for row in history}, {self.send.call_args.args[0]})
        self.assertEqual([(row["mail_id"], row["summary_source"], row["fallback_reason"]) for row in history],
                         [(first, "ollama", None), (second, "rules", "timeout")])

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

    def run_kakao_tick(self, now):
        account = Mock()
        account.access_token.return_value = "fake-token"
        send = make_kakao_sender(account, "https://example.invalid")
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with (
            patch("mail_agent.Event", return_value=stop),
            patch("mail_agent.Thread"),
            patch("mail_agent.dispatch_due", side_effect=lambda *args, **kwargs: dispatch_due(
                *args, **kwargs, clock=lambda: now)),
            redirect_stdout(StringIO()),
        ):
            run_notifications(self.path, (), "account", {"MESSENGER_PROVIDER": "kakao"}, send, 60,
                              TEXT_LIMIT, render_mail=kakao_mail_renderer(self.path, None))

    def review(self, *args):
        argv = ["mail-agent", "--db", str(self.path), "notification-review", *args]
        with patch("sys.argv", argv), redirect_stdout(StringIO()) as output:
            self.assertEqual(main(), 0)
        return json.loads(output.getvalue())

    def test_kakao_received_after_lost_response_is_not_resent_on_restart(self):
        open_outbox(self.db, "account")
        first = local(30, 9)
        mail_id = self.insert("accepted-without-response", first, subject="가상 응답 단절 시험",
                              body="검수 자료를 확인해 주세요.")
        accepted = []
        with patch("mail_kakao.http.client.HTTPSConnection") as connect:
            api = connect.return_value
            api.request.side_effect = lambda *request: accepted.append(request)
            api.getresponse.side_effect = RemoteDisconnected("response lost after acceptance")
            self.run_kakao_tick(first)
            held, = self.review("list")["notifications"]
            self.assertEqual(held["attempts"], 1)
            self.assertEqual(held["last_result"], "transport_error")
            self.assertEqual(held["mail_ids"], [mail_id])
            _, _, body, _ = api.request.call_args.args
            self.assertIn("가상 응답 단절 시험", json.loads(parse_qs(body)["template_object"][0])["text"])

            restarted = first + timedelta(minutes=5)
            self.run_kakao_tick(restarted)
            self.assertEqual(self.review("list")["notifications"], [held])
            self.assertEqual(api.request.call_count, 1)

            result = self.review("resolve", held["id"], "--received")
            self.assertEqual((result["status"], result["attempts"], result["last_result"]),
                             ("sent", 1, "operator_confirmed_received"))
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                self.review("resolve", held["id"], "--not-received")
            self.run_kakao_tick(restarted)
            self.assertEqual(api.request.call_count, 1)
            self.assertEqual(len(accepted), 1)
            self.assertEqual(self.review("list")["notifications"], [])

    def test_kakao_not_received_can_be_retried_after_operator_confirmation(self):
        open_outbox(self.db, "account")
        first = local(30, 9)
        self.insert("not-delivered", first, subject="가상 미수신 시험", body="검수 자료를 확인해 주세요.")
        with patch("mail_kakao.http.client.HTTPSConnection") as connect:
            api = connect.return_value
            api.request.side_effect = RemoteDisconnected("connection lost before acceptance")
            self.run_kakao_tick(first)
            held, = self.review("list")["notifications"]
            self.assertEqual(api.request.call_count, 1)

            result = self.review("resolve", held["id"], "--not-received")
            self.assertEqual((result["status"], result["attempts"], result["last_result"]),
                             ("pending", 1, "operator_confirmed_not_received"))
            api.request.side_effect = None
            api.getresponse.return_value = Mock(status=200)
            api.getresponse.return_value.read.return_value = b'{"result_code": 0}'
            self.run_kakao_tick(first + timedelta(minutes=5))
            self.run_kakao_tick(first + timedelta(minutes=6))
            self.assertEqual(api.request.call_count, 2)
            self.assertEqual(api.request.call_args_list[0], api.request.call_args_list[1])
            result = self.db.execute("SELECT id, status, attempts, last_result FROM notifications").fetchone()
            self.assertEqual(tuple(result), (held["id"], "sent", 2, "200"))

    def test_kakao_restart_holds_interrupted_and_legacy_transport_attempts(self):
        open_outbox(self.db, "account")
        first = local(30, 9)
        self.insert("legacy-error", first)
        self.send.side_effect = RemoteDisconnected("legacy automatic retry")
        self.assertEqual(self.dispatch(first)["retry"], 1)
        self.insert("interrupted", first)
        with patch("mail_kakao.http.client.HTTPSConnection") as connect:
            api = connect.return_value
            api.getresponse.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.run_kakao_tick(first)
            self.assertEqual(api.request.call_count, 1)
            self.run_kakao_tick(first + timedelta(minutes=5))
            self.assertEqual(api.request.call_count, 1)
            self.assertCountEqual(
                [(job["last_result"], job["attempts"]) for job in self.review("list")["notifications"]],
                [("transport_error", 1), ("worker_interrupted", 1)],
            )

    def test_kakao_retries_throttling_but_holds_unknown_server_result(self):
        open_outbox(self.db, "account")
        first = local(30, 9)
        throttled_id = self.insert("throttled", first)
        server_error_id = self.insert("server-error", first)
        with patch("mail_kakao.http.client.HTTPSConnection") as connect:
            api = connect.return_value
            api.getresponse.side_effect = [
                Mock(status=429, read=Mock(return_value=b"{}")),
                Mock(status=503, read=Mock(return_value=b"{}")),
                Mock(status=200, read=Mock(return_value=b'{"result_code": 0}')),
            ]
            self.run_kakao_tick(first)
            held, = self.review("list")["notifications"]
            self.assertEqual((held["last_result"], held["mail_ids"]), ("503", [server_error_id]))

            self.run_kakao_tick(first + timedelta(seconds=15))
            self.assertEqual(api.request.call_count, 3)
            self.assertEqual(api.request.call_args_list[0], api.request.call_args_list[2])
            self.assertEqual(self.review("list")["notifications"], [held])
            resolved = self.db.execute("""
                SELECT n.status FROM notifications n JOIN notification_messages nm ON nm.notification_id = n.id
                WHERE nm.message_row_id = ?
            """, (throttled_id,)).fetchone()
            self.assertEqual(resolved["status"], "sent")

    def test_sqlite_restore_preserves_sent_and_pending_mail_for_restarted_dispatch(self):
        def collect(db, now, uidls):
            messages = []
            for uidl in uidls:
                message = EmailMessage()
                message["Subject"] = uidl
                message.set_content("금요일까지 검수 자료를 제출해 주세요.")
                messages.append(message.as_bytes(policy=policy.SMTP))
            mailbox = Mock()
            mailbox.uidl.return_value = (b"+OK", [f"{number} {uidl}".encode()
                                                 for number, uidl in enumerate(uidls, 1)], 0)
            mailbox.retr.side_effect = lambda number: (b"+OK", messages[number - 1].splitlines(), 0)
            with patch("mail_agent.datetime", wraps=datetime) as mail_clock:
                mail_clock.now.return_value = now
                return sync_mailbox(db, mailbox, "account")

        self.assertEqual(self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        backup = self.path.with_suffix(".backup.sqlite3")
        restored = self.path.with_suffix(".restored.sqlite3")
        self.addCleanup(backup.unlink, missing_ok=True)
        self.addCleanup(restored.unlink, missing_ok=True)

        open_outbox(self.db, "account")
        self.assertTrue(set_server_baseline(self.db, "account", 0, ["existing"]))
        first = local(30, 9)
        self.assertEqual(collect(self.db, first, ["existing", "sent", "pending"])["saved"], 3)
        self.send.side_effect = [(200, 0), (429, 90)]
        self.assertEqual(self.dispatch(first), {"sent": 1, "retry": 1, "failed": 0})
        sent_before, pending_before = self.send.call_args_list
        before_backup = list(self.db.iterdump())

        with closing(sqlite3.connect(backup)) as backup_db:
            self.db.backup(backup_db)
            self.assertEqual(list(backup_db.iterdump()), before_backup)
            with closing(sqlite3.connect(restored)) as restored_db:
                backup_db.backup(restored_db)
                self.assertEqual(restored_db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(list(restored_db.iterdump()), before_backup)

        self.send.reset_mock(side_effect=True)
        with closing(open_db(restored)) as restarted:
            open_outbox(restarted, "account")
            later = first + timedelta(minutes=2)
            self.assertEqual(collect(restarted, later, ["pending", "existing", "sent", "new"]),
                             {"seen": 4, "saved": 1, "duplicates": 3})
            self.assertEqual(self.dispatch(later, restarted), {"sent": 2, "retry": 0, "failed": 0})
            retried, new_delivery = self.send.call_args_list
            self.assertEqual(retried, pending_before)
            self.assertIn("new", new_delivery.args[1])
            self.assertNotIn(sent_before.args[0], [call.args[0] for call in self.send.call_args_list])
            self.assertEqual(self.dispatch(later, restarted)["sent"], 0)
            self.assertEqual(self.send.call_count, 2)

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

    def test_kakao_digest_packs_whole_entries_at_the_200_character_boundary(self):
        for combined_length in (200, 201):
            with self.subTest(combined_length=combined_length):
                sender = Mock(return_value=(200, 0))
                account = f"boundary-{combined_length}"
                open_outbox(self.db, account)
                first_core = "가" * 80
                first_id = self.insert("first", local(27, 19), account=account,
                                       subject="RE: 검수 자료", body=first_core)
                second_id = self.insert("second", local(28, 10), account=account, subject="계약 검토")
                first = f"검수 자료 · #{first_id}\n{first_core}"
                second_title = f"계약 검토 · #{second_id}\n"
                prefix = f"아침 메일 요약 · 2건\n{first}\n{second_title}"
                second_core = "나" * (combined_length - len(prefix))
                with self.db:
                    self.db.execute("UPDATE messages SET body = ? WHERE id = ?", (second_core, second_id))

                counts = dispatch_due(self.db, account, sender, clock=lambda: local(30, 8), text_limit=200,
                                      render_mail=kakao_mail_renderer(self.path, None),
                                      render_digest=kakao_digest_renderer(self.path))
                messages = [call.args[1] for call in sender.call_args_list]
                if combined_length == 200:
                    self.assertEqual(messages, [prefix + second_core])
                else:
                    header = "아침 메일 요약 · 1건\n"
                    self.assertEqual(messages, [header + first, header + second_title + second_core])
                self.assertEqual(counts["sent"], len(messages))
                self.assertTrue(all(len(message) <= 200 for message in messages))

    def test_kakao_digest_shortens_an_oversized_entry_without_losing_its_mail_id(self):
        open_outbox(self.db, "account")
        self.insert("long", local(27, 19), subject="긴 검수 자료", body="가" * 350)
        counts = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 8),
                              text_limit=200, render_mail=kakao_mail_renderer(self.path, None),
                              render_digest=kakao_digest_renderer(self.path))
        self.assertEqual(counts["sent"], 1)
        message = self.send.call_args.args[1]
        header, title, core = message.splitlines()
        self.assertEqual(header, "아침 메일 요약 · 1건")
        self.assertEqual(title, "긴 검수 자료 · #1")
        self.assertTrue(core.startswith("가"))
        self.assertTrue(core.endswith("…"))
        self.assertLessEqual(len(message), 200)

    def test_kakao_digest_keeps_forwarded_schedule_and_support_condition_in_core(self):
        open_outbox(self.db, "account")
        self.insert("forwarded", local(27, 19), subject="FW: [고객사] DR 전환 지원", body=(
            "전달된 메시지\n한국 시간: 11/30 01:00~05:00\n"
            "오픈채팅방에 미리 참여해 주세요. 서비스 정지 및 시작 중 문제가 생길 때만 지원 부탁드립니다.\n"
            "참여코드: 1234"
        ))
        counts = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 8), text_limit=200,
                              render_mail=kakao_mail_renderer(self.path, None),
                              render_digest=kakao_digest_renderer(self.path))
        self.assertEqual(counts["sent"], 1)
        _, title, core = self.send.call_args.args[1].splitlines()
        self.assertEqual(title, "[고객사] DR 전환 지원 · #1")
        self.assertIn("11/30 01:00~05:00 (한국 시간)", core)
        self.assertIn("문제가 생길 때만 지원", core)
        self.assertNotIn("1234", core)

    def test_kakao_digest_includes_a_separate_due_line_in_the_core(self):
        open_outbox(self.db, "account")
        self.insert("due", local(27, 19), subject="검수자료 제출",
                    body="테스트 결과표를 회신해 주세요.\n금요일 15:00까지")
        counts = dispatch_due(self.db, "account", self.send, clock=lambda: local(30, 8), text_limit=200,
                              render_mail=kakao_mail_renderer(self.path, None),
                              render_digest=kakao_digest_renderer(self.path))
        self.assertEqual(counts["sent"], 1)
        _, title, core = self.send.call_args.args[1].splitlines()
        self.assertEqual(title, "검수자료 제출 · #1")
        self.assertIn("테스트 결과표를 회신해 주세요.", core)
        self.assertEqual(core.count("금요일 15:00까지"), 1)
