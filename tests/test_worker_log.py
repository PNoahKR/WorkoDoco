from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mail_worker_log import LogPolicy, WorkerLog


class WorkerLogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "mail.sqlite3"

    def test_first_event_after_korean_midnight_starts_new_file(self):
        now = datetime(2026, 12, 14, 14, 59, 59, tzinfo=timezone.utc)
        with closing(WorkerLog(self.db, clock=lambda: now)) as log:
            log.emit("mail_saved", mail_id=1)
            now += timedelta(seconds=1)
            log.emit("mail_saved", mail_id=2)
            archive, = log.path.parent.glob("*.jsonl.gz")
            with gzip.open(archive, "rt", encoding="utf-8") as stream:
                self.assertEqual(json.load(stream)["mail_id"], 1)
            self.assertEqual(json.loads(log.path.read_bytes())["mail_id"], 2)

    def test_utf8_size_rollover_then_total_limit_evicts_oldest(self):
        policy = LogPolicy(rotation="size", max_size_mb=1, max_total_size_mb=2, compress=False)
        with closing(WorkerLog(self.db, policy)) as log:
            for number in range(1, 4):
                log.emit("pop3_poll", poll_id=number, detail="가" * 240_000)
            files = list(log.path.parent.glob("*.jsonl"))
            self.assertEqual(sorted(json.loads(p.read_bytes())["poll_id"] for p in files), [2, 3])
            self.assertLessEqual(sum(p.stat().st_size for p in files), 2 * 1024**2)

    def test_restart_expires_only_owned_logs_in_custom_directory(self):
        directory = self.root / "custom"
        policy = LogPolicy(directory=str(directory), retention_days=7, compress=False)
        for db, mail_id in ((self.db, 1), (self.root / "other.sqlite3", 3)):
            with closing(WorkerLog(db, policy)) as log:
                log.emit("mail_saved", mail_id=mail_id)
        unrelated = directory / "notes.jsonl"
        unrelated.write_bytes(b"keep")
        for path in directory.glob("*.jsonl"):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        with closing(WorkerLog(self.db, policy)) as log:
            log.emit("mail_saved", mail_id=2)
        self.assertEqual(unrelated.read_bytes(), b"keep")
        files = [p for p in directory.glob("*.jsonl") if p != unrelated]
        self.assertEqual(sorted(json.loads(p.read_bytes())["mail_id"] for p in files), [2, 3])

    def test_disabled_does_not_create_log_directory(self):
        with closing(WorkerLog(self.db, LogPolicy(enabled=False))) as log:
            log.emit("worker_started")
        self.assertFalse((self.root / "logs").exists())
        with closing(WorkerLog(self.db)) as log:
            log.emit("worker_started")
            self.assertEqual(json.loads(log.path.read_bytes())["event"], "worker_started")

    def test_config_filters_and_keeps_other_live_runs(self):
        from mail_agent import load_settings

        config = self.root / "test.toml"
        config.write_text('[logging]\nlevel = "WARNING"\ncompress = true\n', encoding="utf-8")
        policy = load_settings(config, environ={})["logging_policy"]
        with closing(WorkerLog(self.db, policy)) as first:
            first.emit("pop3_poll", status="ok")
            first.emit("summary_selected", fallback_reason="timeout")
            with closing(WorkerLog(self.db, policy)) as second:
                second.emit("send_result", status="pending")
                first.emit("pop3_poll", status="failed")
                self.assertEqual(json.loads(second.path.read_bytes())["status"], "pending")
                events = [json.loads(line)["event"] for line in first.path.read_bytes().splitlines()]
                self.assertEqual(events, ["summary_selected", "pop3_poll"])

    def test_bad_config_fails_before_worker_start(self):
        from mail_agent import load_settings

        config = self.root / "test.toml"
        for setting in ('rotation = "hourly"', 'level = "oops"', 'enabled = "false"',
                        'compress = 1', 'retention_days = 0', 'max_size_mb = true',
                        'max_total_size_mb = 3', 'directory = ""', 'max_size = 1'):
            with self.subTest(setting=setting), self.assertRaisesRegex(ValueError, "logging"):
                config.write_text("[logging]\n" + setting, encoding="utf-8")
                load_settings(config, environ={})
