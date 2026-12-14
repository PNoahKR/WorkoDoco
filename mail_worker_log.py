"""Per-run JSON Lines operational events and retention."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfileobj
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
from time import perf_counter


KST = timezone(timedelta(hours=9))
MIB = 1024 ** 2


def elapsed_ms(started):
    return round((perf_counter() - started) * 1000, 2)


@dataclass(frozen=True)
class LogPolicy:
    enabled: bool = True
    directory: str | None = None
    level: str = "INFO"
    rotation: str = "daily"
    max_size_mb: int = 10
    retention_days: int = 30
    max_total_size_mb: int = 500
    compress: bool = True

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.compress) is not bool:
            raise ValueError("[logging] enabled와 compress는 true 또는 false입니다.")
        if any(type(n) is not int for n in (self.max_size_mb, self.retention_days, self.max_total_size_mb)):
            raise ValueError("[logging] 파일 용량, 보관 일수, 전체 용량은 정수여야 합니다.")
        if self.directory is not None and not isinstance(self.directory, str):
            raise ValueError("[logging] directory는 문자열입니다.")
        if self.directory is not None and (not self.directory.strip() or "\0" in self.directory):
            raise ValueError("[logging] directory에 로그 폴더 경로를 지정하세요.")
        if self.level not in ("INFO", "WARNING", "ERROR"):
            raise ValueError("[logging] level은 INFO, WARNING, ERROR 중 하나입니다.")
        if self.rotation not in ("daily", "size"):
            raise ValueError("[logging] rotation은 daily 또는 size입니다.")
        if min(self.max_size_mb, self.retention_days, self.max_total_size_mb) < 1:
            raise ValueError("[logging] 파일 용량, 보관 일수, 전체 용량은 양의 정수여야 합니다.")
        if self.max_total_size_mb < self.max_size_mb:
            raise ValueError("[logging] max_total_size_mb는 max_size_mb 이상이어야 합니다.")

    def accepts(self, fields):
        if self.level == "INFO" or fields.get("status") == "failed":
            return True
        return self.level == "WARNING" and (
            fields.get("status") in ("pending", "awaiting_confirmation")
            or bool(fields.get("fallback_reason"))
        )


def _lock_file(stream):
    if os.name == "nt":
        import msvcrt
        # Lock beyond the data so Windows readers can still read the JSON lines.
        stream.seek(2**40)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        stream.seek(0)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _compress(path, modified):
    archive = path.with_suffix(".jsonl.gz")
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        with path.open("rb") as source, gzip.open(staging, "wb") as target:
            copyfileobj(source, target)
        os.utime(staging, (modified, modified))
        staging.replace(archive)
        path.unlink()
    finally:
        staging.unlink(missing_ok=True)
    return archive


class WorkerLog:
    def __init__(self, db_path, policy=LogPolicy(), *, clock=lambda: datetime.now(timezone.utc)):
        self.policy = policy
        self.clock = clock
        self.lock = Lock()
        self.write_failed = False
        self.path = self.stream = None
        self.directory = Path(policy.directory).expanduser() if policy.directory else db_path.parent / "logs"
        key = sha256(os.fsencode(db_path.resolve())).hexdigest()[:16]
        self.prefix = f"worker-{key}-"
        self.pattern = re.compile(self.prefix + r"\d{8}T\d{12}Z-[a-z0-9_]{8}\.jsonl(?:\.gz)?")
        if policy.enabled:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._open(self.clock())

    def _open(self, now):
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        stream = NamedTemporaryFile(mode="ab", prefix=f"{self.prefix}{stamp}-", suffix=".jsonl",
                                    dir=self.directory, delete=False)
        try:
            _lock_file(stream)
        except OSError:
            stream.close()
            raise
        if self.stream:
            self.stream.close()
        self.stream = stream
        self.path = Path(stream.name)
        self.day = now.astimezone(KST).date()
        self.remaining = 0
        self.checked_day = None

    def close(self):
        with self.lock:
            if self.stream:
                self.stream.close()
                self.stream = None

    def _maintain(self, now, active_size):
        cutoff = now.timestamp() - self.policy.retention_days * 86400
        remaining = self.policy.max_total_size_mb * MIB - active_size
        archives = []
        for path in self.path.parent.iterdir():
            if path == self.path or not self.pattern.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            info = path.stat()
            if path.suffix == ".jsonl":
                # A crashed worker releases its lock, so its last segment is recoverable.
                with path.open("r+b") as raw:
                    try:
                        _lock_file(raw)
                    except OSError:
                        remaining -= info.st_size
                        continue
            if info.st_mtime <= cutoff:
                path.unlink()
                continue
            if self.policy.compress and path.suffix == ".jsonl":
                path = _compress(path, info.st_mtime)
                info = path.stat()
            archives.append((info.st_mtime_ns, path, info.st_size))
            remaining -= info.st_size
        for _, path, size in sorted(archives):
            if remaining >= 0:
                break
            path.unlink()
            remaining += size
        self.remaining = remaining
        self.checked_day = now.astimezone(KST).date()

    def emit(self, event, **fields):
        with self.lock:
            if not self.stream:
                return
            now = self.clock()
            day = now.astimezone(KST).date()
            try:
                size = self.stream.tell()
                if self.policy.accepts(fields):
                    entry = {"timestamp": now.isoformat(timespec="milliseconds"), "event": event, **fields}
                    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
                    full = size + len(line) > self.policy.max_size_mb * MIB
                    if size and (full or (self.policy.rotation == "daily" and day != self.day)):
                        self._open(now)
                        print(f"워커 로그 · {self.path}", flush=True)
                    self.stream.write(line)
                    self.stream.flush()
                    self.remaining -= len(line)
                if self.remaining < 0 or day != self.checked_day:
                    self._maintain(now, self.stream.tell())
                self.write_failed = False
            except OSError:
                if not self.write_failed:
                    print("워커 로그 기록 또는 보관 처리에 실패했습니다.", file=sys.stderr, flush=True)
                self.write_failed = True
