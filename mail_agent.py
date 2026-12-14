"""One-shot POP3S inbox import and local summaries."""

import argparse
from collections import ChainMap
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
import getpass
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import poplib
import re
import sqlite3
import ssl
import sys
from threading import Event, Thread
from time import perf_counter
import tomllib
from uuid import uuid4

from mail_ai import (
    OLLAMA_DEFAULT_MODEL, OLLAMA_DEFAULT_PORT, redact_excerpt, request_brief, request_ollama_brief,
    request_ollama_work_brief,
)
from mail_export import save_work_folder
from mail_kakao import TEXT_LIMIT, KakaoAccount, make_kakao_sender
from mail_notifications import (
    RenderedSummary, dispatch_due, list_summary_history, list_uncertain_notifications, make_webhook, open_outbox, recover_uncertain_notifications,
    refresh_unsent_summaries, resolve_uncertain_notification, send_test_summary,
    set_server_baseline,
)
from mail_search import REQUEST_HEADER, display_text, read_mail, read_mail_db, request_search_terms, search_local
from mail_summary import Evidence, WorkDetails, analyze_work, relevant_excerpts, summarize, support_window_summary

from mail_worker_log import LogPolicy, WorkerLog, elapsed_ms

DEFAULT_DB = Path(".mail-agent") / "mail.sqlite3"
GROUPWARE_DB = Path(".mail-agent") / "groupware-test.sqlite3"
DEFAULT_WORK_ROOT = Path(".mail-agent") / "work"
LOCAL_CONFIG = Path("mail_agent.local.toml")
LOCAL_ENV = Path(".env")
AI_ENV_KEYS = {"OPENAI_API_KEY", "OPENAI_MODEL"}
CONFIG_FIELDS = {
    "pop3": {
        "host": ("POP3_HOST", str),
        "port": ("POP3_PORT", int),
        "username": ("POP3_USER", str),
        "ca_file": ("POP3_CA_FILE", str),
        "received_by": ("POP3_RECEIVED_BY", str),
    },
    "messenger": {
        "provider": ("MESSENGER_PROVIDER", str),
        "webhook_url": ("MESSENGER_WEBHOOK_URL", str),
        "ca_file": ("MESSENGER_CA_FILE", str),
        "flow_webhook_token": ("FLOW_WEBHOOK_TOKEN", str),
    },
    "kakao": {
        "rest_api_key": ("KAKAO_REST_API_KEY", str),
        "client_secret": ("KAKAO_CLIENT_SECRET", str),
        "link_url": ("KAKAO_LINK_URL", str),
    },
    "rag": {
        "documents_dir": ("MAIL_SEARCH_DOCUMENTS", str),
    },
    "work": {
        "root": ("MAIL_WORK_ROOT", str),
    },
    "ai": {
        "provider": ("MAIL_AI_PROVIDER", str),
        "model": ("OLLAMA_MODEL", str),
        "port": ("OLLAMA_PORT", int),
        "kakao_brief": ("KAKAO_WORK_BRIEF", bool),
        "auto_send": ("MAIL_AI_AUTO_SEND", bool),
    },
}


def load_dotenv(path, keys):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    except UnicodeError as error:
        raise ValueError(".env 파일을 UTF-8로 저장하세요.") from error

    values = {}
    for line in lines:
        key, separator, value = line.partition("=")
        key = key.strip()
        if separator and key in keys:
            value = value.strip()
            if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                value = value[1:-1]
            values[key] = value
    return values


def ai_provider(settings):
    return settings.get("MAIL_AI_PROVIDER", "").strip().lower() or "openai"


def load_settings(config_path=None, environ=None, *, include_ai=False, include_pop3=False):
    path = config_path or LOCAL_CONFIG
    log_policy = LogPolicy()
    values = {}
    if config_path is not None or path.exists():
        try:
            sections = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (tomllib.TOMLDecodeError, UnicodeError) as error:
            raise ValueError("설정 파일의 TOML 형식과 UTF-8 인코딩을 확인하세요.") from error
        except FileNotFoundError as error:
            raise ValueError("지정한 설정 파일을 찾을 수 없습니다.") from error
        for name, entries in sections.items():
            if name == "logging" and isinstance(entries, dict):
                try:
                    log_policy = LogPolicy(**entries)
                except TypeError as error:
                    raise ValueError("[logging] 항목 이름과 값 형식을 예시 파일과 비교하세요.") from error
                continue
            if name not in CONFIG_FIELDS or not isinstance(entries, dict):
                raise ValueError("설정 파일에는 [pop3], [messenger], [kakao], [rag], [work], [ai], [logging] 표를 사용할 수 있습니다.")
            for key, value in entries.items():
                field = CONFIG_FIELDS[name].get(key)
                if field is None or type(value) is not field[1]:
                    if name == "ai":
                        raise ValueError("[ai]의 provider와 model은 문자열, port는 정수, kakao_brief와 auto_send는 true 또는 false입니다.")
                    raise ValueError(
                        f"[{name}] 설정 항목 또는 값 형식이 올바르지 않습니다. "
                        "예시 파일을 확인하세요. POP3 비밀번호는 .env에 설정하거나 실행 중에 입력하세요."
                    )
                values[field[0]] = value
    process = os.environ if environ is None else environ
    dotenv_keys = AI_ENV_KEYS.copy() if include_ai and ai_provider(ChainMap(process, values)) == "openai" else set()
    if include_pop3:
        dotenv_keys.add("POP3_PASSWORD")
    dotenv = load_dotenv(LOCAL_ENV, dotenv_keys) if dotenv_keys else {}
    return ChainMap({"logging_policy": log_policy}, process, dotenv, values)


class HtmlText(HTMLParser):
    BLOCKS = {"br", "div", "h1", "h2", "h3", "li", "p", "td", "tr", "blockquote"}
    HIDDEN = {"head", "script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in self.HIDDEN:
            self.hidden = tag
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden == tag:
                self.hidden = None
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def message_body(mail):
    part = mail.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        try:
            body = part.get_content()
        except LookupError:
            body = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            parser = HtmlText()
            parser.feed(body)
            parser.close()
            body = "".join(parser.parts)
    return body.strip()


def forwarded_bodies(mail):
    return [
        message_body(message)
        for part in mail.walk()
        if part.get_content_type() == "message/rfc822" and part.is_multipart()
        for message in part.iter_parts()
    ]


def parse_mail(raw, *, include_work=False):
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(mail.get("Subject", "")).strip() or "(제목 없음)"
    body = message_body(mail)
    attached = forwarded_bodies(mail)
    parsed = {
        "subject": subject,
        "sender": str(mail.get("From", "")),
        "message_id": str(mail.get("Message-ID", "")),
        "date_header": str(mail.get("Date", "")),
        "body": body,
        "summary": summarize(subject, body, attached),
        "trace": str(mail.get("Received", "")),
    }
    if include_work:
        parsed["work"] = analyze_work(subject, body, attached)
    return parsed


def received_time(header, trusted_host, first_seen):
    """Use only the topmost trace header from the configured receiving host."""
    if not trusted_host:
        return None
    route, separator, stamp = header.rpartition(";")
    match = re.search(r"\bby\s+([^\s(;]+)", route, flags=re.I)
    if not separator or not match or match[1].rstrip(".").lower() != trusted_host.rstrip(".").lower():
        return None
    try:
        received = parsedate_to_datetime(stamp)
    except (ValueError, OverflowError):
        return None
    if received.tzinfo is not None and received <= first_seen:
        return received.astimezone(timezone.utc).isoformat(timespec="seconds")
    return None


def open_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY,
                account_id TEXT NOT NULL,
                uidl TEXT NOT NULL,
                message_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                subject TEXT NOT NULL,
                date_header TEXT NOT NULL,
                body TEXT NOT NULL,
                summary TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                received_at TEXT,
                raw_message BLOB,
                UNIQUE (account_id, uidl)
            )
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
            if "received_at" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN received_at TEXT")
            if "raw_message" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN raw_message BLOB")
            db.execute("""
                CREATE TABLE IF NOT EXISTS message_work (
                    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    requests_json TEXT NOT NULL,
                    assignees_json TEXT NOT NULL,
                    deadlines_json TEXT NOT NULL
                )
            """)
    except sqlite3.Error:
        db.close()
        raise
    return db


def save_work(db, mail_id, details):
    result = db.execute("""
        INSERT INTO message_work (message_id, requests_json, assignees_json, deadlines_json)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (message_id) DO UPDATE SET
            requests_json = excluded.requests_json,
            assignees_json = excluded.assignees_json,
            deadlines_json = excluded.deadlines_json
        WHERE message_work.requests_json != excluded.requests_json
           OR message_work.assignees_json != excluded.assignees_json
           OR message_work.deadlines_json != excluded.deadlines_json
    """, (mail_id, json.dumps(details.requests, ensure_ascii=False),
          json.dumps([asdict(owner) for owner in details.assignees], ensure_ascii=False),
          json.dumps([asdict(due) for due in details.deadlines], ensure_ascii=False)))
    return result.rowcount


def work_from_saved_mail(mail):
    raw = mail["raw_message"]
    attached = forwarded_bodies(BytesParser(policy=policy.default).parsebytes(raw)) if raw else ()
    return analyze_work(mail["subject"], mail["body"], attached)


def refresh_work(db):
    counts = {"reviewed": 0, "updated": 0}
    with db:
        db.execute("BEGIN IMMEDIATE")
        for mail in db.execute("SELECT id, subject, body, raw_message FROM messages ORDER BY id"):
            counts["reviewed"] += 1
            counts["updated"] += save_work(db, mail["id"], work_from_saved_mail(mail))
    return counts


def mailbox_uidls(client):
    try:
        _, lines, _ = client.uidl()
    except poplib.error_proto:
        raise ValueError("그룹웨어 서버에서 POP3 UIDL을 조회할 수 없습니다.") from None
    entries = {}
    for line in lines:
        parts = line.split()
        if len(parts) != 2 or not parts[0].isdigit():
            raise ValueError("서버가 잘못된 UIDL 응답을 보냈습니다.")
        number, uidl = parts
        if not 1 <= len(uidl) <= 70 or any(not 33 <= byte <= 126 for byte in uidl):
            raise ValueError("서버가 잘못된 UIDL 값을 보냈습니다.")
        number = int(number)
        if number < 1 or number in entries:
            raise ValueError("서버가 잘못된 UIDL 메시지 번호를 보냈습니다.")
        entries[number] = uidl.decode("ascii")
    return entries


def sync_mailbox(db, client, account_id, trusted_host=None, *, on_saved=None):
    """Use session-local numbers for RETR and stable UIDLs for persistence."""
    entries = mailbox_uidls(client)
    first_seen = datetime.now(timezone.utc)

    counts = {"seen": len(entries), "saved": 0, "duplicates": 0}
    for number, uidl in entries.items():
        existing = db.execute(
            "SELECT 1 FROM messages WHERE account_id = ? AND uidl = ?", (account_id, uidl)
        ).fetchone()
        if existing:
            counts["duplicates"] += 1
            continue
        _, raw_lines, _ = client.retr(number)
        raw = b"\r\n".join(raw_lines) + b"\r\n"
        mail = parse_mail(raw, include_work=True)
        details = mail.pop("work")
        mail.update(
            account_id=account_id,
            uidl=uidl,
            first_seen_at=first_seen.isoformat(timespec="seconds"),
            received_at=received_time(mail.pop("trace"), trusted_host, first_seen),
            raw_message=raw,
        )
        with db:
            inserted = db.execute("""
                INSERT INTO messages (
                    account_id, uidl, message_id, sender, subject, date_header, body,
                    summary, first_seen_at, received_at, raw_message
                ) VALUES (
                    :account_id, :uidl, :message_id, :sender, :subject, :date_header, :body,
                    :summary, :first_seen_at, :received_at, :raw_message
                )
                ON CONFLICT (account_id, uidl) DO NOTHING
                RETURNING id
            """, mail).fetchone()
            if inserted is not None:
                save_work(db, inserted["id"], details)
        if inserted is not None and on_saved is not None:
            on_saved(inserted["id"])
        key = "saved" if inserted is not None else "duplicates"
        counts[key] += 1
    return counts


@contextmanager
def connect_pop3(host, port, username, password, *, ca_file=None):
    if any("\r" in value or "\n" in value for value in (username, password)):
        raise ValueError("POP3 인증 정보에 줄바꿈을 사용할 수 없습니다.")
    tls = ssl.create_default_context()
    if ca_file:
        tls.load_verify_locations(cafile=ca_file)
    client = poplib.POP3_SSL(host, port, timeout=30, context=tls)
    try:
        client.user(username)
        client.pass_(password)
        yield client
        client.quit()
    finally:
        client.close()


class DemoMailbox:
    """In-memory mailbox that supplies the same UIDL and RETR shape as poplib."""

    account_id = "demo"

    def __init__(self):
        mail = EmailMessage()
        mail["Subject"] = "검수자료 제출 요청"
        mail["From"] = "qa@example.invalid"
        mail["Message-ID"] = "<demo-1@example.invalid>"
        mail.set_content(
            "안녕하세요.\n검수 체크리스트와 테스트 결과표를 준비해 주세요.\n"
            "금요일 15시까지 회신 부탁드립니다.\n감사합니다.\n"
        )
        self.raw = mail.as_bytes(policy=policy.SMTP)

    def uidl(self):
        return b"+OK", [b"1 demo-1"], 8

    def retr(self, number):
        if number != 1:
            raise ValueError("존재하지 않는 데모 메일 번호입니다.")
        return b"+OK", self.raw.splitlines(), len(self.raw)


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def list_messages(db, account_id, limit):
    return [dict(row) for row in db.execute("""
        SELECT id, account_id, uidl, sender, subject, date_header, first_seen_at, summary,
               raw_message IS NOT NULL AS has_original
        FROM messages
        WHERE :account_id IS NULL OR account_id = :account_id
        ORDER BY id DESC LIMIT :limit
    """, {"account_id": account_id, "limit": limit})]


def refresh_summaries(db):
    counts = {"reviewed": 0, "updated": 0, "from_saved_body": 0, "from_original": 0}
    with db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT id, subject, body, summary, raw_message FROM messages ORDER BY id"):
            counts["reviewed"] += 1
            if row["raw_message"] is None:
                summary = summarize(row["subject"], row["body"])
                counts["from_saved_body"] += 1
            else:
                summary = parse_mail(row["raw_message"])["summary"]
                counts["from_original"] += 1
            if summary != row["summary"]:
                db.execute("UPDATE messages SET summary = ? WHERE id = ?", (summary, row["id"]))
                counts["updated"] += 1
        refresh_unsent_summaries(db)
    return counts


def pop3_identity(settings):
    host = settings.get("POP3_HOST", "").strip()
    username = settings.get("POP3_USER", "")
    try:
        port = int(settings.get("POP3_PORT", 995))
    except ValueError:
        raise ValueError("POP3 포트를 1~65535 사이의 정수로 설정하세요.") from None
    if not host or not username or not 1 <= port <= 65535:
        raise ValueError("설정 파일 또는 환경 변수에 POP3 서버 주소, 계정 및 유효한 포트를 지정하세요.")
    return host, port, username, json.dumps([host.lower().rstrip("."), port, username])


def pop3_settings(settings):
    host, port, username, account_id = pop3_identity(settings)
    password = settings.get("POP3_PASSWORD")
    if password is None:
        if not sys.stdin.isatty():
            raise ValueError("비대화형 실행에서는 .env 파일이나 환경 변수에 POP3_PASSWORD를 설정하세요.")
        password = getpass.getpass("POP3 비밀번호: ")
    if not password:
        raise ValueError("POP3 비밀번호를 입력하세요.")
    return (host, port, username, password), account_id


def collect_once(db, connection, account_id, settings, *, on_saved=None):
    with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
        return sync_mailbox(db, client, account_id, settings.get("POP3_RECEIVED_BY", "").strip(),
                            on_saved=on_saved)


def kakao_account(settings):
    return KakaoAccount(settings.get("KAKAO_REST_API_KEY", ""), settings.get("KAKAO_CLIENT_SECRET"))


def configured_sender(settings):
    provider = settings.get("MESSENGER_PROVIDER", "webhook").strip().lower()
    if provider == "kakao":
        return make_kakao_sender(kakao_account(settings), settings.get("KAKAO_LINK_URL", "")), TEXT_LIMIT
    if provider != "webhook":
        raise ValueError("[messenger]의 provider는 kakao 또는 webhook이어야 합니다.")
    return make_webhook(
        settings.get("MESSENGER_WEBHOOK_URL", ""),
        ca_file=settings.get("MESSENGER_CA_FILE"),
        flow_token=settings.get("FLOW_WEBHOOK_TOKEN"),
    ), None


def run_notifications(path, connection, account_id, settings, send, poll_seconds, text_limit=None, *,
                      new_only=False, render_mail=None, render_digest=None):
    stop = Event()
    hold_uncertain = settings.get("MESSENGER_PROVIDER", "webhook").strip().lower() == "kakao"

    def collect():
        while not stop.is_set():
            started = perf_counter()
            poll_id = uuid4().hex
            saved = []

            def on_saved(mail_id):
                saved.append(mail_id)
                emit("mail_saved", poll_id=poll_id, mail_id=mail_id)

            try:
                with closing(open_db(path)) as db:
                    counts = collect_once(db, connection, account_id, settings, on_saved=on_saved)
                emit("pop3_poll", poll_id=poll_id, status="ok", duration_ms=elapsed_ms(started), **counts)
                if counts["saved"]:
                    print(f"새 메일 저장 {counts['saved']}건", flush=True)
            except (OSError, poplib.error_proto, sqlite3.Error, ValueError) as error:
                emit("pop3_poll", poll_id=poll_id, status="failed", duration_ms=elapsed_ms(started),
                     saved=len(saved), error_type=type(error).__name__)
                print("POP3 수집에 실패했습니다. 다음 주기에 다시 시도합니다.", file=sys.stderr, flush=True)
            stop.wait(poll_seconds)

    policy = settings.get("logging_policy", LogPolicy())
    with closing(WorkerLog(path, policy)) as log, closing(open_db(path)) as db:
        emit = log.emit
        print(f"워커 로그 · {log.path or '비활성화'}", flush=True)
        emit("worker_started", provider="kakao" if hold_uncertain else "webhook", poll_seconds=poll_seconds)
        open_outbox(db, account_id)
        if hold_uncertain:
            recovered = recover_uncertain_notifications(db, account_id)
            if recovered:
                print(f"이전 카카오톡 발송 {recovered}건을 수신 확인 대기로 보류했습니다.", flush=True)
        if new_only:
            revision = 1 if render_mail else 0
            ready = db.execute("""
                SELECT server_baseline_ready AND server_baseline_revision >= ?
                FROM notification_accounts WHERE account_id = ?
            """, (revision, account_id)).fetchone()[0]
            if not ready:
                start_after = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE account_id = ?",
                                         (account_id,)).fetchone()[0]
                started = perf_counter()
                try:
                    with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
                        uidls = mailbox_uidls(client)
                except (OSError, poplib.error_proto, ValueError) as error:
                    emit("pop3_baseline", status="failed", error_type=type(error).__name__,
                         duration_ms=elapsed_ms(started))
                    raise
                emit("pop3_baseline", status="ok", seen=len(uidls), duration_ms=elapsed_ms(started))
                if set_server_baseline(db, account_id, start_after, uidls.values(), revision=revision):
                    print(f"최초 발송 기준 저장 완료. 서버에서 확인한 기존 {len(uidls)}통은 발송에서 제외합니다.",
                          flush=True)
        print("자동 수집·알림을 시작합니다. 평일 08:00~19:00(한국 시간), 종료는 Ctrl+C입니다.", flush=True)
        collector = Thread(target=collect, daemon=True)
        collector.start()
        try:
            while not stop.is_set():
                counts = dispatch_due(db, account_id, send, text_limit=text_limit, render_mail=render_mail,
                                      render_digest=render_digest, hold_uncertain=hold_uncertain, emit=emit)
                if counts["sent"] or counts["retry"] or counts["failed"]:
                    print(f"메신저 발송 {counts['sent']}건, 재시도 대기 {counts['retry']}건, "
                          f"영구 실패 {counts['failed']}건", flush=True)
                if counts.get("awaiting_confirmation"):
                    print(f"카카오톡 발송 {counts['awaiting_confirmation']}건을 수신 확인 대기로 보류했습니다.",
                          flush=True)
                stop.wait(2)
        finally:
            stop.set()


def print_search_hits(hits, skipped, *, empty_message="검색과 일치하는 메일이나 문서 구절을 찾지 못했습니다."):
    if not hits:
        print(empty_message)
    for number, hit in enumerate(hits, 1):
        source = hit.source
        print(f"[{number}] [{source.kind}] {display_text(source.title)}")
        print(f"    {hit.excerpt}")
        if source.mail_id is not None:
            print(f"    출처 · {source.path} · 메일 #{source.mail_id} · {hit.location}")
            print(f"    {display_text(source.sender)} · {display_text(source.date)}")
        else:
            print(f"    출처 · {source.path} · {hit.location}")
            for path in hit.duplicate_paths:
                print(f"    같은 내용 · {path}")
    for path, reason in skipped:
        print(f"검색에서 제외된 파일 · {path} · {reason}", file=sys.stderr)


def document_directory(args, settings=None):
    if settings is None:
        settings = load_settings(args.config)
    configured = settings.get("MAIL_SEARCH_DOCUMENTS", "").strip()
    return args.docs or (Path(configured).expanduser() if configured else None)


def clip_kakao_text(text, budget):
    return text if len(text) <= budget else text[:budget - 1].rstrip() + "…"


def kakao_title(subject):
    return redact_excerpt(re.sub(r"^(?:\s*(?:re|fwd?|답장|전달)\s*:\s*)+", "", subject,
                                  flags=re.I)) or "(제목 없음)"


def kakao_mail_excerpts(mail):
    raw = mail["raw_message"]
    attached = forwarded_bodies(BytesParser(policy=policy.default).parsebytes(raw)) if raw else ()
    excerpts, _ = relevant_excerpts(mail["subject"], mail["body"], attached)
    return excerpts


def kakao_rule_content(mail, details):
    excerpts = kakao_mail_excerpts(mail)
    if window := support_window_summary(mail["subject"], excerpts):
        return list(window), True

    requests = [
        redact_excerpt(re.sub(r"^요청(?:\s*사항)?\s*[:：]\s*", "", request))
        for request in details.requests if not REQUEST_HEADER.match(request.strip())
    ]
    specific = [request for request in requests if request_search_terms((request,))[1]]
    return (specific or requests or [redact_excerpt(line) for line in excerpts])[:2], False


def kakao_preview_text(mail, details, hits, limit=TEXT_LIMIT, *, brief=None):
    sender, address = parseaddr(mail["sender"])
    sender = redact_excerpt(sender) or address or "미상"
    title = kakao_title(mail["subject"])
    footer = f"메일 #{mail['id']}"
    deadlines = [redact_excerpt(entry.value) for entry in details.deadlines]
    assignees = [redact_excerpt(entry.value) for entry in details.assignees]
    preserve_content = bool(brief)
    if brief:
        content = [brief.summary]
        content.extend(value for value in (brief.schedule, brief.condition)
                       if value and not any(value in line for line in content))
        extra = [f"확인 · {brief.confirmation}"] if brief.confirmation else []
    else:
        content, preserve_content = kakao_rule_content(mail, details)
        extra = [f"담당 · {', '.join(filter(None, assignees))}"] if any(assignees) else []
    content = list(dict.fromkeys(filter(None, content))) or ["원문 확인"]
    extra.extend(f"기한 · {due}" for due in dict.fromkeys(filter(None, deadlines))
                 if not any(due in line for line in content) and f"기한 · {due}" not in extra)

    sender_limit, title_limit = 24, 52
    header = [f"보낸 사람 · {clip_kakao_text(sender, sender_limit)}",
              f"제목 · {clip_kakao_text(title, title_limit)}", "내용"]
    lines = [f"- {line}" for line in content]
    if len("\n".join([*header, *lines, *extra, footer])) > limit:
        header = [f"보낸 사람 · {clip_kakao_text(sender, 16)}", f"제목 · {clip_kakao_text(title, 30)}", "내용"]

    fixed = len("\n".join([*header, footer])) + 1
    available = limit - fixed
    if preserve_content:
        kept = [*lines]
    else:
        kept = []
    reserved = sum(len(line) + 1 for line in kept)
    metadata = []
    for line in extra:
        if len(line) + 1 <= available - reserved - 18:
            metadata.append(line)
            reserved += len(line) + 1
    if not preserve_content:
        for line in lines:
            room = available - reserved - 1
            if room < 10:
                break
            kept.append(clip_kakao_text(line, room))
            reserved += len(kept[-1]) + 1
    if reserved > available and brief:
        return None, []
    if not kept or reserved > available:
        kept = ["- 원문 확인"]
    kept.extend(metadata)
    text = "\n".join([*header, *kept, footer])
    displayed = []
    for hit in hits:
        if hit.source.kind != "문서":
            continue
        page = re.match(r"\d+쪽", hit.location)
        location = page[0] if page else hit.location.removeprefix("문서 ")
        prefix, suffix = "출처 [1] · ", f" · {location}"
        room = limit - len(text) - 1 - len(prefix) - len(suffix)
        document = display_text(hit.source.title)
        if room >= min(12, len(document)):
            text = "\n".join([*header, *kept, prefix + clip_kakao_text(document, room) + suffix, footer])
            displayed.append(hit)
        break
    return text, displayed


def work_notification_material(db_path, mail_id, documents, limit, *, include_original=False, include_receipt=False):
    mail = read_mail(db_path, mail_id, include_work=True, include_original=include_original,
                     include_receipt=include_receipt)
    if mail["requests_json"] is None:
        details = work_from_saved_mail(mail)
    else:
        details = WorkDetails(
            tuple(json.loads(mail["requests_json"])),
            tuple(Evidence(**entry) for entry in json.loads(mail["assignees_json"])),
            tuple(Evidence(**entry) for entry in json.loads(mail["deadlines_json"])),
        )
    hits, skipped = [], []
    if documents is not None:
        subject = mail["subject"] if mail["subject"] != "(제목 없음)" else ""
        query = " ".join((subject, *details.requests))
        hits, skipped = search_local(query, db_path, documents, limit, documents_only=True,
                                     work_requests=details.requests)
    return mail, details, hits, skipped


def select_work_documents(args, settings):
    selections = {}
    for paths, copy in ((args.reference, False), (args.copy, True)):
        for path in paths:
            path = path.expanduser().resolve()
            if path in selections and selections[path] != copy:
                raise ValueError(f"한 문서에는 --reference와 --copy 중 하나만 지정하세요. {path}")
            selections[path] = copy
    if not selections:
        return []

    documents = document_directory(args, settings)
    if documents is None:
        raise ValueError("선택한 문서를 확인하려면 --docs 또는 [rag].documents_dir을 지정하세요.")
    _, _, hits, _ = work_notification_material(args.db, args.id, documents, 50)
    by_path = {hit.source.path: hit for hit in hits}
    for path in selections:
        if path not in by_path:
            raise ValueError(f"관련 문서의 대표 경로를 지정하세요. preview에서 경로를 확인할 수 있습니다. {path}")
    return [(by_path[path], copy) for path, copy in selections.items()]


def repeated_mail_id(db_path, mail):
    if not mail["account_id"] or not mail["body"].strip():
        return None
    with read_mail_db(db_path) as db:
        match = db.execute("""
            SELECT id FROM (
                SELECT id, sender, subject, body FROM messages
                WHERE account_id = ? AND id < ? ORDER BY id DESC LIMIT 50
            )
            WHERE sender = ? AND subject = ? AND body = ?
            ORDER BY id DESC LIMIT 1
        """, (mail["account_id"], mail["id"], mail["sender"], mail["subject"], mail["body"])).fetchone()
    return match["id"] if match else None


def kakao_work_brief_text(mail, details, brief, repeated, limit=TEXT_LIMIT):
    sender, address = parseaddr(mail["sender"])
    header = f"{clip_kakao_text(redact_excerpt(sender) or address or '미상', 18)} · "
    header += clip_kakao_text(kakao_title(mail["subject"]), 38)
    footer = f"메일 #{mail['id']}"
    metadata = [f"기한 · {due}" for due in dict.fromkeys(
        redact_excerpt(entry.value) for entry in details.deadlines
    ) if due]
    if repeated:
        metadata.append(f"동일 본문 · #{repeated}")
    assignees = ", ".join(dict.fromkeys(filter(None, (redact_excerpt(entry.value) for entry in details.assignees))))
    if assignees:
        metadata.append(f"담당 · {clip_kakao_text(assignees, 22)}")
    budget = limit - len("\n".join([header, *metadata, footer])) - 3
    if budget < 18:
        return None
    lines = []
    if brief.action and brief.action != brief.summary and budget >= 50:
        action_label = "조치 요청 · " if assignees else "조치 요청(담당 확인) · "
        action_budget = min(65, budget // 2)
        action = brief.action if len(action_label) + len(brief.action) <= action_budget else "원문 확인"
        lines.append(action_label + action)
        budget -= len(lines[0]) + 1
    elif brief.action and not assignees and budget >= 36:
        lines.append("요청 있음 · 담당 확인")
        budget -= len(lines[0]) + 1
    return "\n".join([header, f"- {clip_kakao_text(brief.summary, budget)}", *lines, *metadata, footer])


def kakao_mail_renderer(db_path, documents, *, work_brief_options=None, summarize_mail=None, audit=False):
    if documents is not None and not documents.is_dir():
        raise ValueError("지정한 문서 폴더가 존재하지 않거나 접근할 수 없습니다.")

    def render(mail_id, limit):
        failures = []
        if work_brief_options is not None:
            mail, details, _, _ = work_notification_material(
                db_path, mail_id, None, 3, include_original=True, include_receipt=True
            )
            brief = request_ollama_work_brief(
                kakao_mail_excerpts(mail), mail["subject"], *work_brief_options,
                report=lambda reason: failures.append(f"work_brief:{reason}"),
            )
            if brief:
                text = kakao_work_brief_text(mail, details, brief, repeated_mail_id(db_path, mail), limit)
                if text:
                    return RenderedSummary(text, "ollama_work_brief") if audit else text
                failures.append("work_brief:message_too_long")
        mail, details, hits, _ = work_notification_material(db_path, mail_id, documents, 3, include_original=True)
        if summarize_mail:
            brief = summarize_mail(mail, failures.append)
            if brief:
                text = kakao_preview_text(mail, details, hits, limit, brief=brief)[0]
                if text:
                    print(f"메일 #{mail_id} · Ollama 요약 적용", flush=True)
                    return RenderedSummary(text, "ollama") if audit else text
                failures.append("message_too_long")
        if failures:
            print(f"메일 #{mail_id} · Ollama 대신 규칙 기반 알림 사용 ({', '.join(failures)})", flush=True)
        text = kakao_preview_text(mail, details, hits, limit)[0]
        return RenderedSummary(text, "rules", ", ".join(failures) or "disabled") if audit else text

    return render


def kakao_digest_renderer(db_path, *, summarize_mail=None, audit=False):
    def render(mail_id, limit):
        mail, details, _, _ = work_notification_material(db_path, mail_id, None, 3, include_original=True)
        content, preserve_content = kakao_rule_content(mail, details)
        core = " ".join(dict.fromkeys(filter(None, content))) or "원문 확인"
        suffix = f" · #{mail_id}\n"
        budget = limit - len(suffix)
        source, failures = "rules", []
        if summarize_mail:
            brief = summarize_mail(mail, failures.append)
            if brief:
                parts = [brief.summary]
                parts.extend(value for value in (brief.schedule, brief.condition, brief.confirmation)
                             if value and not any(value in part for part in parts))
                ai_core = " ".join(parts)
                if len(ai_core) <= budget - 10:
                    core, preserve_content = ai_core, True
                    source = "ollama"
                    print(f"메일 #{mail_id} · Ollama 요약 적용", flush=True)
                else:
                    failures.append("message_too_long")
            if failures:
                print(f"메일 #{mail_id} · Ollama 대신 규칙 기반 알림 사용 ({', '.join(failures)})", flush=True)
        title_limit = min(52, budget // 2)
        if preserve_content:
            title_limit = min(title_limit, max(1, budget - len(core)))
        title = clip_kakao_text(kakao_title(mail["subject"]), title_limit)
        core_limit = budget - len(title)
        deadline = next((due for entry in details.deadlines
                         if (due := redact_excerpt(entry.value)) and due not in core), "")
        if deadline:
            tail = f" · {deadline}"
            available = core_limit - len(tail)
            if available >= (len(core) if preserve_content else 1):
                core = clip_kakao_text(core, available) + tail
        text = title + suffix + clip_kakao_text(core, core_limit)
        reason = (", ".join(failures) or "disabled") if source == "rules" else None
        return RenderedSummary(text, source, reason) if audit else text

    return render


def ollama_options(settings):
    if ai_provider(settings) != "ollama":
        raise ValueError("로컬 업무 브리핑에는 [ai] provider = \"ollama\"를 지정하세요.")
    model = settings.get("OLLAMA_MODEL", "").strip() or OLLAMA_DEFAULT_MODEL
    if model.lower().endswith((":cloud", "-cloud")):
        raise ValueError("[ai] model 또는 OLLAMA_MODEL에 로컬 Ollama 모델을 지정하세요.")
    port_error = "[ai] port 또는 OLLAMA_PORT는 1~65535 범위의 정수로 지정하세요."
    try:
        port = int(settings.get("OLLAMA_PORT", OLLAMA_DEFAULT_PORT))
    except (TypeError, ValueError) as error:
        raise ValueError(port_error) from error
    if not 1 <= port <= 65535:
        raise ValueError(port_error)
    return model, port


def request_ai_preview(excerpts, settings):
    provider = ai_provider(settings)
    if provider == "openai":
        return request_brief(excerpts, settings.get("OPENAI_API_KEY", "").strip(),
                             settings.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini")
    if provider != "ollama":
        raise ValueError("[ai] provider 또는 MAIL_AI_PROVIDER는 openai나 ollama로 지정하세요.")
    return request_ollama_brief(excerpts, *ollama_options(settings))


def kakao_work_brief_options(settings):
    enabled = str(settings.get("KAKAO_WORK_BRIEF", False)).strip().lower()
    if enabled in ("false", "0"):
        return None
    if enabled not in ("true", "1"):
        raise ValueError("[ai] kakao_brief는 true 또는 false로 지정하세요.")
    return ollama_options(settings)


def print_work_brief(db_path, mail_id, documents, limit, *, kakao, settings):
    options = ollama_options(settings)
    mail, details, _, _ = work_notification_material(
        db_path, mail_id, None, 3, include_original=True, include_receipt=True
    )
    brief = request_ollama_work_brief(kakao_mail_excerpts(mail), mail["subject"], *options)
    repeated = repeated_mail_id(db_path, mail) if brief else None
    card = kakao_work_brief_text(mail, details, brief, repeated) if brief and kakao else None
    if not brief or (kakao and not card):
        print("Ollama 업무 브리핑을 사용할 수 없어 기존 미리보기를 표시합니다.", file=sys.stderr)
        print_preview(db_path, mail_id, documents, limit, kakao=kakao)
        return
    if kakao:
        print(card)
    else:
        print(f"{kakao_title(mail['subject'])} · 메일 #{mail_id}")
        print(brief.summary)
        if brief.action:
            label = "조치 요청" if details.assignees else "조치 요청(담당 확인)"
            print(f"{label} · {brief.action}")
        for entry in details.assignees:
            print(f"담당 · {redact_excerpt(entry.value)}")
        for entry in details.deadlines:
            print(f"기한 · {redact_excerpt(entry.value)}")
        if repeated:
            print(f"동일 본문 · 메일 #{repeated}")
    print("\nAI 요약 원문 근거")
    for quote in brief.evidence:
        print(f"- {quote}")


def automatic_ollama(settings):
    enabled = str(settings.get("MAIL_AI_AUTO_SEND", False)).strip().lower() in {"true", "1"}
    if not enabled:
        return None
    if ai_provider(settings) != "ollama":
        raise ValueError("[ai].auto_send는 provider = \"ollama\"일 때 사용할 수 있습니다.")

    def summarize_mail(mail, report):
        try:
            options = ollama_options(settings)
        except ValueError:
            report("invalid_configuration")
            return None
        return request_ollama_brief(kakao_mail_excerpts(mail), *options, report=report)

    return summarize_mail


def print_preview(db_path, mail_id, documents, limit, *, kakao=False, ai_settings=None):
    mail, details, hits, skipped = work_notification_material(
        db_path, mail_id, documents, limit, include_original=kakao
    )

    if kakao:
        text, displayed = kakao_preview_text(mail, details, hits)
        if ai_settings is not None:
            try:
                brief = request_ai_preview(kakao_mail_excerpts(mail), ai_settings)
            except ValueError as error:
                print(error, file=sys.stderr)
                brief = None
            ai_text = kakao_preview_text(mail, details, hits, brief=brief)[0] if brief else None
            if ai_text:
                print(f"메일 #{mail_id} · 카카오톡 AI 미리보기 ({len(ai_text)}/{TEXT_LIMIT}자)")
                print(ai_text)
                print("\nAI 요약 원문 근거")
                print(f"  {brief.evidence}")
                print()
                print("기존 발췌 미리보기")
            else:
                print("AI 요약을 사용할 수 없어 기존 미리보기를 표시합니다.", file=sys.stderr)
        print(f"메일 #{mail_id} · 카카오톡 미리보기 ({len(text)}/{TEXT_LIMIT}자)")
        print(text)
        if displayed:
            print("\n출처 상세")
            for number, hit in enumerate(displayed, 1):
                print(f"  [{number}] {hit.source.path} · {hit.location}")
                print(f"      {hit.excerpt}")
        if documents is None:
            print("\n문서 폴더를 지정하려면 --docs를 사용하세요.")
        return

    print(f"메일 #{mail_id} · {display_text(mail['subject'])}")
    print(f"요약 · {display_text(mail['summary'])}" if mail["summary"] else "요약 · 저장된 내용 없음")
    print("다음 조치")
    for request in details.requests or ("확인된 요청 없음",):
        print(f"  {display_text(request)}")
    for label, entries in (("담당자", details.assignees), ("기한", details.deadlines)):
        print(label)
        if not entries:
            print("  명시된 내용 없음")
        for entry in entries:
            print(f"  {display_text(entry.value)} · 근거: {display_text(entry.sentence)}")
    print("관련 문서 후보")
    if documents is None:
        print("  문서 폴더를 지정하려면 --docs를 사용하세요.")
    else:
        print_search_hits(hits, skipped, empty_message="  요청을 뒷받침하는 본문 근거가 있는 문서를 찾지 못했습니다.")


def main():
    parser = argparse.ArgumentParser(description="POP3S 메일 수집 및 요약 MVP")
    parser.add_argument("--db", type=Path, help="SQLite DB 경로")
    parser.add_argument("--config", type=Path, help="설정 파일 경로 (기본 mail_agent.local.toml)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="샘플 메일로 수집과 재수집 확인")
    commands.add_parser("check", help="POP3S 로그인과 UIDL 조회만 테스트")
    commands.add_parser("sync", help="설정한 POP3S 계정 한 번 수집")
    commands.add_parser("refresh-summaries", help="저장된 메일의 요약만 다시 계산")
    commands.add_parser("refresh-work", help="저장된 메일의 요청, 담당자, 기한과 근거 저장")
    commands.add_parser("kakao-connect", help="카카오톡 나에게 보내기 권한 연결")
    tester = commands.add_parser("test-notification", help="고유 제목으로 지정한 메일 한 통만 테스트 발송")
    tester.add_argument("--subject", required=True)
    tester.add_argument("--after-id", type=int, help="지정한 번호보다 나중에 저장된 메일만 테스트")
    tester.add_argument("--docs", type=Path, help="카카오톡 알림의 출처를 검색할 문서 폴더")
    review = commands.add_parser("notification-review", help="카카오톡 발송 확인 대기 조회와 처리")
    review_commands = review.add_subparsers(dest="review_action", required=True)
    review_commands.add_parser("list", help="수신 확인 대기 알림 조회")
    resolve = review_commands.add_parser("resolve", help="알림의 실제 수신 여부 기록")
    resolve.add_argument("notification_id", help="확인 대기 알림 ID")
    outcome = resolve.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--received", action="store_true", help="수신이 확인되어 발송 완료 처리")
    outcome.add_argument("--not-received", action="store_true", help="미수신이 확인되어 워커 재시도 허용")
    history = commands.add_parser("notification-history", help="최근 자동 알림의 요약 방식과 대체 사유 조회")
    history.add_argument("--limit", type=int, default=30, help="표시할 메일 수")
    runner = commands.add_parser("run", help="POP3S 주기 수집과 업무시간 메신저 알림")
    runner.add_argument("--poll-seconds", type=int, default=120)
    runner.add_argument("--new-only", action="store_true", help="최초 실행 시 서버에 있던 메일을 알림에서 제외")
    runner.add_argument("--docs", type=Path, help="카카오톡 알림의 출처를 검색할 문서 폴더")
    listing = commands.add_parser("list", help="저장된 요약 출력")
    listing.add_argument("--account")
    listing.add_argument("--limit", type=int, default=20)
    search = commands.add_parser("search", help="로컬 메일과 문서 검색 및 출처 조회")
    search.add_argument("query")
    search.add_argument("--docs", type=Path, help="검색에 포함할 사내 문서 폴더")
    search.add_argument("--limit", type=int, default=5)
    show = commands.add_parser("show-mail", help="검색 결과에 인용된 메일 본문 조회")
    show.add_argument("id", type=int)
    preview = commands.add_parser("preview", help="메일 한 통의 다음 조치, 기한과 관련 문서 미리보기")
    preview.add_argument("id", type=int)
    preview.add_argument("--docs", type=Path, help="검색할 사내 문서 폴더")
    preview.add_argument("--limit", type=int, default=3, help="관련 문서 후보 개수")
    preview.add_argument("--kakao", action="store_true", help="카카오톡 200자 알림을 발송 없이 미리보기")
    preview.add_argument("--ai", action="store_true", help="OpenAI API로 요약하고 기존 발췌와 비교")
    preview.add_argument("--work-brief", action="store_true", help="로컬 Ollama 업무 브리핑 미리보기")
    work = commands.add_parser("save-work", help="메일 원문과 선택한 문서를 업무 폴더에 저장")
    work.add_argument("id", type=int, help="메일 번호")
    work.add_argument("work_id", help="업무 ID")
    work.add_argument("--work-root", type=Path, help="업무 폴더 루트")
    work.add_argument("--docs", type=Path, help="검색할 사내 문서 폴더")
    work.add_argument("--reference", type=Path, action="append", default=[], help="출처만 저장할 관련 문서 경로")
    work.add_argument("--copy", type=Path, action="append", default=[], help="사본도 저장할 관련 문서 경로")
    args = parser.parse_args()
    if args.command == "notification-history":
        if args.db is None or not args.db.is_file():
            history.error("--db로 워커가 사용하는 기존 SQLite DB를 지정하세요.")
        if args.limit < 1:
            history.error("--limit은 1 이상이어야 합니다.")
    if args.command == "notification-review" and (args.db is None or not args.db.is_file()):
        review.error("--db로 워커가 사용하는 기존 SQLite DB를 지정하세요.")
    if args.db is None:
        args.db = GROUPWARE_DB if args.command in ("search", "show-mail", "preview", "save-work", "refresh-work") else DEFAULT_DB
    if args.command == "list" and args.limit < 1:
        listing.error("--limit은 양수여야 합니다.")
    if args.command == "run" and args.poll_seconds < 1:
        runner.error("--poll-seconds는 양수여야 합니다.")
    if args.command == "test-notification" and args.after_id is not None and args.after_id < 0:
        tester.error("--after-id는 0 이상이어야 합니다.")
    if args.command == "search" and not 1 <= args.limit <= 50:
        search.error("--limit은 1~50 사이여야 합니다.")
    if args.command == "preview" and not 1 <= args.limit <= 50:
        preview.error("--limit은 1~50 사이여야 합니다.")

    if args.command == "preview" and args.ai and not args.kakao:
        preview.error("--ai는 --kakao와 함께 사용하세요.")
    if args.command == "preview" and args.ai and args.work_brief:
        preview.error("--ai와 --work-brief 중 하나만 지정하세요.")

    try:
        if args.command == "search":
            documents = document_directory(args)
            if documents is None:
                print("문서 폴더 설정이 없어 저장된 메일만 검색합니다.", file=sys.stderr)
            hits, skipped = search_local(args.query, args.db, documents, args.limit)
            print_search_hits(hits, skipped)
        elif args.command == "preview":
            settings = load_settings(args.config, include_ai=args.ai)
            documents = document_directory(args, settings)
            if args.work_brief:
                print_work_brief(args.db, args.id, documents, args.limit, kakao=args.kakao, settings=settings)
            else:
                print_preview(args.db, args.id, documents, args.limit,
                              kakao=args.kakao, ai_settings=settings if args.ai else None)
        elif args.command == "show-mail":
            print_json(read_mail(args.db, args.id))
        elif args.command == "save-work":
            settings = load_settings(args.config)
            configured_root = settings.get("MAIL_WORK_ROOT", "").strip()
            root = args.work_root or (Path(configured_root) if configured_root else DEFAULT_WORK_ROOT)
            mail = read_mail(args.db, args.id, include_original=True, include_receipt=True)
            selections = select_work_documents(args, settings)
            print_json(save_work_folder(root, args.work_id, mail, selections))
        elif args.command == "check":
            settings = load_settings(args.config, include_pop3=True)
            connection, _ = pop3_settings(settings)
            with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
                entries = mailbox_uidls(client)
            print_json({"connected": True, "visible_messages": len(entries)})
        elif args.command == "sync":
            settings = load_settings(args.config, include_pop3=True)
            connection, account_id = pop3_settings(settings)
            with closing(open_db(args.db)) as db:
                counts = collect_once(db, connection, account_id, settings)
            print_json(counts)
        elif args.command == "kakao-connect":
            kakao_account(load_settings(args.config)).connect()
            print_json({"kakao_connected": True})
        elif args.command == "run":
            settings = load_settings(args.config, include_pop3=True)
            connection, account_id = pop3_settings(settings)
            send, text_limit = configured_sender(settings)
            summarize_mail = automatic_ollama(settings) if text_limit else None
            render_mail = kakao_mail_renderer(
                args.db, document_directory(args, settings), work_brief_options=kakao_work_brief_options(settings),
                summarize_mail=summarize_mail, audit=True
            ) if text_limit else None
            render_digest = kakao_digest_renderer(args.db, summarize_mail=summarize_mail, audit=True) if text_limit else None
            run_notifications(args.db, connection, account_id, settings, send, args.poll_seconds, text_limit,
                              new_only=args.new_only or render_mail is not None, render_mail=render_mail,
                              render_digest=render_digest)
        elif args.command == "notification-history":
            with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
                db.row_factory = sqlite3.Row
                print_json({"notifications": list_summary_history(db, args.limit)})
        elif args.command == "notification-review":
            mode = "ro" if args.review_action == "list" else "rw"
            with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode={mode}", uri=True, timeout=30)) as db:
                db.row_factory = sqlite3.Row
                if args.review_action == "list":
                    print_json({"notifications": list_uncertain_notifications(db)})
                else:
                    print_json(resolve_uncertain_notification(db, args.notification_id, received=args.received))
        elif args.command == "test-notification":
            if not args.db.is_file():
                raise ValueError("테스트 메일을 수집한 기존 SQLite DB 경로를 지정하세요.")
            settings = load_settings(args.config)
            _, _, _, account_id = pop3_identity(settings)
            send, text_limit = configured_sender(settings)
            render_mail = kakao_mail_renderer(
                args.db, document_directory(args, settings), work_brief_options=kakao_work_brief_options(settings)
            ) if text_limit else None
            with closing(open_db(args.db)) as db:
                counts = send_test_summary(db, account_id, args.subject, send, text_limit=text_limit,
                                           render_mail=render_mail, after_id=args.after_id)
            print_json(counts)
        elif args.command == "refresh-summaries":
            if not args.db.is_file():
                raise ValueError("요약을 갱신할 기존 SQLite DB 경로를 지정하세요.")
            with closing(open_db(args.db)) as db:
                counts = refresh_summaries(db)
            print_json(counts)
        elif args.command == "refresh-work":
            if not args.db.is_file():
                raise ValueError("업무 항목을 저장할 기존 SQLite DB 경로를 지정하세요.")
            with closing(open_db(args.db)) as db:
                counts = refresh_work(db)
            print_json(counts)
        else:
            with closing(open_db(args.db)) as db:
                if args.command == "demo":
                    mailbox = DemoMailbox()
                    first = sync_mailbox(db, mailbox, mailbox.account_id)
                    second = sync_mailbox(db, mailbox, mailbox.account_id)
                    print_json({"first_sync": first, "second_sync": second,
                                "messages": list_messages(db, mailbox.account_id, 1)})
                else:
                    print_json(list_messages(db, args.account, args.limit))
    except KeyboardInterrupt:
        return 0
    except ssl.SSLCertVerificationError:
        parser.exit(1, "오류: POP3S 서버 인증서를 검증할 수 없습니다.\n")
    except poplib.error_proto:
        parser.exit(1, "오류: POP3 로그인 또는 메일 조회 요청이 거부되었습니다.\n")
    except OSError:
        parser.exit(1, "오류: 서버 연결 또는 로컬 파일 작업에 실패했습니다.\n")
    except sqlite3.Error:
        parser.exit(1, "오류: SQLite 작업에 실패했습니다. DB 경로와 쓰기 권한을 확인하세요.\n")
    except ValueError as error:
        parser.exit(1, f"오류: {error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
