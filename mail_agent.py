"""One-shot POP3S inbox import and local summaries."""

import argparse
from collections import ChainMap
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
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
import tomllib

from mail_kakao import TEXT_LIMIT, KakaoAccount, make_kakao_sender
from mail_notifications import (
    dispatch_due, make_webhook, open_outbox, refresh_unsent_summaries, send_test_summary,
    set_server_baseline,
)
from mail_search import display_text, read_mail, search_local
from mail_summary import analyze_work, summarize


DEFAULT_DB = Path(".mail-agent") / "mail.sqlite3"
GROUPWARE_DB = Path(".mail-agent") / "groupware-test.sqlite3"
LOCAL_CONFIG = Path("mail_agent.local.toml")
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
}


def load_settings(config_path=None, environ=None):
    path = config_path or LOCAL_CONFIG
    values = {}
    if config_path is not None or path.exists():
        try:
            sections = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (tomllib.TOMLDecodeError, UnicodeError) as error:
            raise ValueError("설정 파일의 TOML 형식과 UTF-8 인코딩을 확인하세요.") from error
        except FileNotFoundError as error:
            raise ValueError("지정한 설정 파일을 찾을 수 없습니다.") from error
        for name, entries in sections.items():
            if name not in CONFIG_FIELDS or not isinstance(entries, dict):
                raise ValueError("설정 파일에는 [pop3], [messenger], [kakao], [rag] 표를 사용할 수 있습니다.")
            for key, value in entries.items():
                field = CONFIG_FIELDS[name].get(key)
                if field is None or type(value) is not field[1]:
                    raise ValueError(
                        f"[{name}] 설정 항목 또는 값 형식이 올바르지 않습니다. "
                        "예시 파일을 확인하고 비밀번호는 실행 시 입력하세요."
                    )
                values[field[0]] = value
    return ChainMap(os.environ if environ is None else environ, values)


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


def parse_mail(raw):
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(mail.get("Subject", "")).strip() or "(제목 없음)"
    body = message_body(mail)
    return {
        "subject": subject,
        "sender": str(mail.get("From", "")),
        "message_id": str(mail.get("Message-ID", "")),
        "date_header": str(mail.get("Date", "")),
        "body": body,
        "summary": summarize(subject, body, forwarded_bodies(mail)),
        "trace": str(mail.get("Received", "")),
    }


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
    except sqlite3.Error:
        db.close()
        raise
    return db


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


def sync_mailbox(db, client, account_id, trusted_host=None):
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
        mail = parse_mail(raw)
        mail.update(
            account_id=account_id,
            uidl=uidl,
            first_seen_at=first_seen.isoformat(timespec="seconds"),
            received_at=received_time(mail.pop("trace"), trusted_host, first_seen),
            raw_message=raw,
        )
        with db:
            result = db.execute("""
                INSERT INTO messages (
                    account_id, uidl, message_id, sender, subject, date_header, body,
                    summary, first_seen_at, received_at, raw_message
                ) VALUES (
                    :account_id, :uidl, :message_id, :sender, :subject, :date_header, :body,
                    :summary, :first_seen_at, :received_at, :raw_message
                )
                ON CONFLICT (account_id, uidl) DO NOTHING
            """, mail)
        key = "saved" if result.rowcount else "duplicates"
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
            raise ValueError("비대화형 실행에서는 POP3_PASSWORD를 설정하세요.")
        password = getpass.getpass("POP3 비밀번호: ")
    if not password:
        raise ValueError("POP3 비밀번호를 입력하세요.")
    return (host, port, username, password), account_id


def collect_once(db, connection, account_id, settings):
    with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
        return sync_mailbox(db, client, account_id, settings.get("POP3_RECEIVED_BY", "").strip())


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
                      new_only=False):
    stop = Event()

    def collect():
        while not stop.is_set():
            try:
                with closing(open_db(path)) as db:
                    counts = collect_once(db, connection, account_id, settings)
                if counts["saved"]:
                    print(f"새 메일 저장 {counts['saved']}건", flush=True)
            except (OSError, poplib.error_proto, sqlite3.Error, ValueError):
                print("POP3 수집에 실패했습니다. 다음 주기에 다시 시도합니다.", file=sys.stderr, flush=True)
            stop.wait(poll_seconds)

    with closing(open_db(path)) as db:
        open_outbox(db, account_id)
        if new_only:
            ready = db.execute("SELECT server_baseline_ready FROM notification_accounts WHERE account_id = ?",
                               (account_id,)).fetchone()[0]
            if not ready:
                start_after = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE account_id = ?",
                                         (account_id,)).fetchone()[0]
                with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
                    uidls = mailbox_uidls(client)
                if set_server_baseline(db, account_id, start_after, uidls.values()):
                    print(f"최초 발송 기준 저장 완료. 서버에서 확인한 기존 {len(uidls)}통은 발송에서 제외합니다.",
                          flush=True)
        print("자동 수집·알림을 시작합니다. 평일 08:00~19:00(한국 시간), 종료는 Ctrl+C입니다.", flush=True)
        collector = Thread(target=collect, daemon=True)
        collector.start()
        try:
            while not stop.is_set():
                counts = dispatch_due(db, account_id, send, text_limit=text_limit)
                if any(counts.values()):
                    print(f"메신저 발송 {counts['sent']}건, 재시도 대기 {counts['retry']}건, "
                          f"영구 실패 {counts['failed']}건", flush=True)
                stop.wait(2)
        finally:
            stop.set()


def print_search_hits(hits, skipped):
    if not hits:
        print("검색과 일치하는 메일이나 문서 구절을 찾지 못했습니다.")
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


def document_directory(args):
    settings = load_settings(args.config)
    configured = settings.get("MAIL_SEARCH_DOCUMENTS", "").strip()
    return args.docs or (Path(configured).expanduser() if configured else None)


def print_preview(db_path, mail_id, documents, limit):
    mail = read_mail(db_path, mail_id, include_original=True)
    raw = mail["raw_message"]
    forwarded = forwarded_bodies(BytesParser(policy=policy.default).parsebytes(raw)) if raw else ()
    details = analyze_work(mail["subject"], mail["body"], forwarded)
    hits, skipped = [], []
    if documents is not None:
        subject = mail["subject"] if mail["subject"] != "(제목 없음)" else ""
        query = " ".join((subject, *details.requests))
        hits, skipped = search_local(query, db_path, documents, limit, documents_only=True)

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
        print_search_hits(hits, skipped)


def main():
    parser = argparse.ArgumentParser(description="POP3S 메일 수집 및 요약 MVP")
    parser.add_argument("--db", type=Path, help="SQLite DB 경로")
    parser.add_argument("--config", type=Path, help="설정 파일 경로 (기본 mail_agent.local.toml)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="샘플 메일로 수집과 재수집 확인")
    commands.add_parser("check", help="POP3S 로그인과 UIDL 조회만 테스트")
    commands.add_parser("sync", help="설정한 POP3S 계정 한 번 수집")
    commands.add_parser("refresh-summaries", help="저장된 메일의 요약만 다시 계산")
    commands.add_parser("kakao-connect", help="카카오톡 나에게 보내기 권한 연결")
    tester = commands.add_parser("test-notification", help="고유 제목으로 지정한 메일 한 통만 테스트 발송")
    tester.add_argument("--subject", required=True)
    runner = commands.add_parser("run", help="POP3S 주기 수집과 업무시간 메신저 알림")
    runner.add_argument("--poll-seconds", type=int, default=120)
    runner.add_argument("--new-only", action="store_true", help="최초 실행 시 서버에 있던 메일을 알림에서 제외")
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
    args = parser.parse_args()
    if args.db is None:
        args.db = GROUPWARE_DB if args.command in ("search", "show-mail", "preview") else DEFAULT_DB
    if args.command == "list" and args.limit < 1:
        listing.error("--limit은 양수여야 합니다.")
    if args.command == "run" and args.poll_seconds < 1:
        runner.error("--poll-seconds는 양수여야 합니다.")
    if args.command == "search" and not 1 <= args.limit <= 50:
        search.error("--limit은 1~50 사이여야 합니다.")
    if args.command == "preview" and not 1 <= args.limit <= 50:
        preview.error("--limit은 1~50 사이여야 합니다.")

    try:
        if args.command == "search":
            documents = document_directory(args)
            if documents is None:
                print("문서 폴더 설정이 없어 저장된 메일만 검색합니다.", file=sys.stderr)
            hits, skipped = search_local(args.query, args.db, documents, args.limit)
            print_search_hits(hits, skipped)
        elif args.command == "preview":
            print_preview(args.db, args.id, document_directory(args), args.limit)
        elif args.command == "show-mail":
            print_json(read_mail(args.db, args.id))
        elif args.command == "check":
            settings = load_settings(args.config)
            connection, _ = pop3_settings(settings)
            with connect_pop3(*connection, ca_file=settings.get("POP3_CA_FILE")) as client:
                entries = mailbox_uidls(client)
            print_json({"connected": True, "visible_messages": len(entries)})
        elif args.command == "sync":
            settings = load_settings(args.config)
            connection, account_id = pop3_settings(settings)
            with closing(open_db(args.db)) as db:
                counts = collect_once(db, connection, account_id, settings)
            print_json(counts)
        elif args.command == "kakao-connect":
            kakao_account(load_settings(args.config)).connect()
            print_json({"kakao_connected": True})
        elif args.command == "run":
            settings = load_settings(args.config)
            connection, account_id = pop3_settings(settings)
            send, text_limit = configured_sender(settings)
            run_notifications(args.db, connection, account_id, settings, send, args.poll_seconds, text_limit,
                              new_only=args.new_only)
        elif args.command == "test-notification":
            if not args.db.is_file():
                raise ValueError("테스트 메일을 수집한 기존 SQLite DB 경로를 지정하세요.")
            settings = load_settings(args.config)
            _, _, _, account_id = pop3_identity(settings)
            send, text_limit = configured_sender(settings)
            with closing(open_db(args.db)) as db:
                counts = send_test_summary(db, account_id, args.subject, send, text_limit=text_limit)
            print_json(counts)
        elif args.command == "refresh-summaries":
            if not args.db.is_file():
                raise ValueError("요약을 갱신할 기존 SQLite DB 경로를 지정하세요.")
            with closing(open_db(args.db)) as db:
                counts = refresh_summaries(db)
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
