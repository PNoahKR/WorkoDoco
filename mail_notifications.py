"""Schedule mail summaries in Korea time and deliver them through a webhook."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import ssl
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from mail_worker_log import elapsed_ms


KST = timezone(timedelta(hours=9))
OPENING = time(8)
CLOSING = time(19)
DIGEST_SIZE = 10
CLAIM_SECONDS = 120


@dataclass(frozen=True)
class RenderedSummary:
    text: str
    source: str
    fallback_reason: str | None = None


def during_work_hours(value):
    local = value.astimezone(KST)
    return local.weekday() < 5 and OPENING <= local.time() < CLOSING


def open_outbox(db, account_id):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS notification_accounts (
            account_id TEXT PRIMARY KEY,
            start_after INTEGER NOT NULL,
            server_baseline_ready INTEGER NOT NULL DEFAULT 0,
            server_baseline_revision INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS notification_baseline_uidls (
            account_id TEXT NOT NULL,
            uidl TEXT NOT NULL,
            PRIMARY KEY (account_id, uidl)
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt INTEGER NOT NULL DEFAULT 0,
            last_result TEXT,
            text_limit INTEGER,
            body_format TEXT NOT NULL DEFAULT 'summary'
        );
        CREATE INDEX IF NOT EXISTS notifications_due
            ON notifications(account_id, status, next_attempt);
        CREATE TABLE IF NOT EXISTS notification_messages (
            message_row_id INTEGER PRIMARY KEY,
            notification_id TEXT NOT NULL REFERENCES notifications(id),
            summary_source TEXT,
            fallback_reason TEXT
        );
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(notifications)")}
        if "text_limit" not in columns:
            db.execute("ALTER TABLE notifications ADD COLUMN text_limit INTEGER")
        if "body_format" not in columns:
            db.execute("ALTER TABLE notifications ADD COLUMN body_format TEXT NOT NULL DEFAULT 'summary'")
        link_columns = {row["name"] for row in db.execute("PRAGMA table_info(notification_messages)")}
        if "summary_source" not in link_columns:
            db.execute("ALTER TABLE notification_messages ADD COLUMN summary_source TEXT")
        if "fallback_reason" not in link_columns:
            db.execute("ALTER TABLE notification_messages ADD COLUMN fallback_reason TEXT")
        account_columns = {row["name"] for row in db.execute("PRAGMA table_info(notification_accounts)")}
        if "server_baseline_ready" not in account_columns:
            db.execute("ALTER TABLE notification_accounts ADD COLUMN server_baseline_ready INTEGER NOT NULL DEFAULT 0")
        if "server_baseline_revision" not in account_columns:
            db.execute("ALTER TABLE notification_accounts ADD COLUMN server_baseline_revision INTEGER NOT NULL DEFAULT 0")
        db.execute("""
            INSERT OR IGNORE INTO notification_accounts (account_id, start_after)
            SELECT ?, COALESCE(MAX(id), 0) FROM messages WHERE account_id = ?
        """, (account_id, account_id))


def set_server_baseline(db, account_id, start_after, uidls, *, revision=0):
    with db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute("""
            UPDATE notification_accounts
            SET start_after = ?, server_baseline_ready = 1, server_baseline_revision = ?
            WHERE account_id = ? AND (server_baseline_ready = 0 OR server_baseline_revision < ?)
        """, (start_after, revision, account_id, revision))
        if not updated.rowcount:
            return False
        db.executemany("INSERT OR IGNORE INTO notification_baseline_uidls VALUES (?, ?)",
                       ((account_id, uidl) for uidl in uidls))
        db.execute("""
            UPDATE notifications SET status = 'skipped', last_result = 'activation_cutoff'
            WHERE account_id = ? AND status = 'pending'
              AND last_result IS NOT 'operator_confirmed_not_received'
        """, (account_id,))
    return True


def notification_text(kind, group, text_limit=None):
    digest = kind == "digest"
    header = f"아침 메일 요약 · {len(group)}건" if digest else "새 메일 요약"
    prefix = "• " if digest else ""
    line_limit = 280
    if text_limit is not None:
        line_limit = min(line_limit, (text_limit - len(header)) // len(group) - 1 - len(prefix))
    lines = []
    for row in group:
        summary = " ".join(row["summary"].split())
        if len(summary) > line_limit:
            summary = summary[:line_limit - 1] + "…"
        lines.append(prefix + summary)
    return "\n".join([header, *lines])


def send_test_summary(db, account_id, subject, send, clock=lambda: datetime.now(timezone.utc), *,
                      text_limit=None, render_mail=None, after_id=None):
    if not during_work_hours(clock()):
        raise ValueError("테스트 발송은 평일 08:00 이상 19:00 미만(한국 시간)에 실행하세요.")
    rows = db.execute("""
        SELECT id, summary, raw_message IS NOT NULL AS has_original FROM messages
        WHERE account_id = ? AND subject = ?
        LIMIT 2
    """, (account_id, subject)).fetchall()
    if not rows:
        raise ValueError("이 DB에 해당 제목의 메일이 없습니다. 같은 DB 경로로 sync를 먼저 실행하세요.")
    if len(rows) > 1:
        raise ValueError("같은 제목의 메일이 여러 통 있습니다. 새 고유 제목으로 테스트하세요.")
    row = rows[0]
    if after_id is not None and row["id"] <= after_id:
        raise ValueError("지정한 수집 기준보다 이전 메일입니다. 새 고유 제목의 테스트 메일을 보내고 sync를 실행하세요.")
    if not row["has_original"]:
        raise ValueError("이 메일에는 원본 MIME이 없습니다. 새 고유 제목의 메일을 보내고 sync를 실행하세요.")

    text = render_mail(row["id"], text_limit) if render_mail else notification_text("individual", rows, text_limit)
    db.execute("""
        CREATE TABLE IF NOT EXISTS test_notifications (
            message_row_id INTEGER PRIMARY KEY,
            notification_id TEXT NOT NULL,
            status TEXT NOT NULL
        )
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT * FROM test_notifications WHERE message_row_id = ?",
                              (row["id"],)).fetchone()
        if previous and previous["status"] == "sent":
            return {"sent": 0, "already_sent": True}
        if previous and previous["status"] == "sending":
            raise ValueError("이전 발송 결과가 불확실합니다. 메신저에서 수신 여부를 확인하세요.")
        notification_id = previous["notification_id"] if previous else uuid4().hex
        db.execute("""
            INSERT INTO test_notifications VALUES (?, ?, 'sending')
            ON CONFLICT(message_row_id) DO UPDATE SET status = 'sending'
        """, (row["id"], notification_id))

    if not during_work_hours(clock()):
        with db:
            db.execute("UPDATE test_notifications SET status = 'rejected' WHERE message_row_id = ?",
                       (row["id"],))
        raise ValueError("업무시간이 끝났습니다. 다음 평일에 다시 실행하세요.")

    try:
        status, _ = send(notification_id, text)
    except (OSError, http.client.HTTPException) as error:
        raise ValueError("테스트 발송 응답을 확인할 수 없습니다. 메신저 수신함을 확인하세요.") from error
    if 200 <= status < 300:
        outcome = "sent"
    elif status == 408 or 500 <= status < 600:
        raise ValueError(f"테스트 발송 결과가 불확실합니다(HTTP {status}). 메신저 수신함을 확인하세요.")
    else:
        outcome = "rejected"
    with db:
        db.execute("UPDATE test_notifications SET status = ? WHERE message_row_id = ?",
                   (outcome, row["id"]))
    if outcome == "rejected":
        raise ValueError(f"메신저가 테스트 발송을 거부했습니다(HTTP {status}).")
    return {"sent": 1, "already_sent": False}


def refresh_unsent_summaries(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(notifications)")}
    if not columns:
        return
    limit_field = "text_limit" if "text_limit" in columns else "NULL AS text_limit"
    summary_only = "AND body_format = 'summary'" if "body_format" in columns else ""
    for notification in db.execute(f"""
        SELECT id, kind, {limit_field} FROM notifications WHERE status = 'pending' AND attempts = 0
        {summary_only}
    """).fetchall():
        group = db.execute("""
            SELECT m.summary FROM notification_messages AS nm
            JOIN messages AS m ON m.id = nm.message_row_id
            WHERE nm.notification_id = ? ORDER BY m.id
        """, (notification["id"],)).fetchall()
        if group:
            db.execute("UPDATE notifications SET text = ? WHERE id = ?",
                       (notification_text(notification["kind"], group, notification["text_limit"]),
                        notification["id"]))


def work_digest_batches(rows, render_entry, text_limit, *, separator="\n\n"):
    def header(size):
        return f"아침 메일 요약 · {size}건\n"

    budget = text_limit - len(header(1))
    group, messages = [], []
    body_length = 0
    for row in rows:
        text = render_entry(row["id"], budget)
        if messages and (len(group) == DIGEST_SIZE or
                         len(header(len(group) + 1)) + body_length + len(separator) + len(text) > text_limit):
            yield group, header(len(group)) + separator.join(messages)
            group, messages = [], []
            body_length = 0
        body_length += (len(separator) if messages else 0) + len(text)
        group.append(row)
        messages.append(text)
    if messages:
        yield group, header(len(group)) + separator.join(messages)


def queue_summaries(db, account_id, now, text_limit=None, *, render_mail=None, render_digest=None, emit=None):
    if not during_work_hours(now):
        return
    local_date = now.astimezone(KST).date()
    unqueued = """
        FROM messages m
        JOIN notification_accounts a ON a.account_id = m.account_id
        LEFT JOIN notification_messages n ON n.message_row_id = m.id
        LEFT JOIN notification_baseline_uidls b ON b.account_id = m.account_id AND b.uidl = m.uidl
        WHERE m.account_id = ? AND m.id > a.start_after AND n.message_row_id IS NULL
          AND b.uidl IS NULL
    """
    rows = db.execute(f"""
        SELECT m.id, m.summary, COALESCE(m.received_at, m.first_seen_at) AS observed_at
        {unqueued}
        ORDER BY m.id
    """, (account_id,)).fetchall()

    digest, individual = [], []
    for row in rows:
        observed = datetime.fromisoformat(row["observed_at"]).astimezone(KST)
        if observed > now:
            continue
        if observed.date() == local_date and during_work_hours(observed):
            individual.append(row)
        else:
            digest.append(row)

    jobs = []
    summaries = {}

    def render_text(render, mail_id, limit):
        result = render(mail_id, limit)
        if isinstance(result, RenderedSummary):
            summaries[mail_id] = (result.source, result.fallback_reason)
            return result.text
        return result

    if render_digest or render_mail:
        separator = "\n" if render_digest else "\n\n"
        def render_entry(mail_id, limit):
            return render_text(render_digest or render_mail, mail_id, limit)

        for group, text in work_digest_batches(digest, render_entry, text_limit, separator=separator):
            jobs.append(("digest", group, text))
    else:
        digest_size = DIGEST_SIZE if text_limit is None else max(1, min(DIGEST_SIZE, (text_limit - 20) // 80))
        for offset in range(0, len(digest), digest_size):
            group = digest[offset:offset + digest_size]
            jobs.append(("digest", group, notification_text("digest", group, text_limit)))
    for row in individual:
        if render_mail:
            text = render_text(render_mail, row["id"], text_limit)
        else:
            text = notification_text("individual", [row], text_limit)
        jobs.append(("individual", [row], text))
    if not jobs:
        return

    queued = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        eligible = {row["id"] for row in db.execute(f"SELECT m.id {unqueued}", (account_id,))}
        for kind, group, text in jobs:
            # A stale digest must be rebuilt so its text and stored mail IDs agree.
            if any(row["id"] not in eligible for row in group):
                continue
            notification_id = uuid4().hex
            body_format = "kakao_work" if render_mail or (kind == "digest" and render_digest) else "summary"
            db.execute("""
                INSERT INTO notifications (id, account_id, kind, text, text_limit, body_format)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (notification_id, account_id, kind, text, text_limit, body_format))
            entries = [
                (row["id"], notification_id, *summaries.get(row["id"], ("rules", "not_configured")))
                for row in group
            ]
            db.executemany("""
                INSERT INTO notification_messages (message_row_id, notification_id, summary_source, fallback_reason)
                VALUES (?, ?, ?, ?)
            """, entries)
            if emit is not None:
                queued.extend(entries)

    for mail_id, notification_id, source, reason in queued:
        emit("summary_selected", mail_id=mail_id, notification_id=notification_id,
             summary_source=source, fallback_reason=reason)


def list_summary_history(db, limit):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(notification_messages)")}
    if not columns:
        return []
    source = "COALESCE(nm.summary_source, 'unknown')" if "summary_source" in columns else "'unknown'"
    reason = "nm.fallback_reason" if "fallback_reason" in columns else "NULL"
    return [dict(row) for row in db.execute(f"""
        SELECT n.id AS notification_id, n.kind, n.status, nm.message_row_id AS mail_id,
               {source} AS summary_source, {reason} AS fallback_reason
        FROM notifications n
        JOIN notification_messages nm ON nm.notification_id = n.id
        ORDER BY n.rowid DESC, nm.message_row_id
        LIMIT ?
    """, (limit,))]


def recover_uncertain_notifications(db, account_id):
    with db:
        return db.execute("""
            UPDATE notifications
            SET last_result = CASE
                    WHEN status = 'sending' THEN 'worker_interrupted'
                    WHEN last_result IS NULL THEN 'transport_error'
                    ELSE last_result
                END,
                status = 'awaiting_confirmation', next_attempt = 0
            WHERE account_id = ? AND (
                status = 'sending' OR (
                    status = 'pending' AND attempts > 0 AND (
                        last_result IS NULL OR last_result IN ('transport_error', '408')
                        OR last_result GLOB '5[0-9][0-9]'
                    )
                )
            )
        """, (account_id,)).rowcount


def list_uncertain_notifications(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'notifications'").fetchone():
        return []

    notifications = {}
    for row in db.execute("""
        SELECT n.id, n.account_id, n.status, n.attempts, n.last_result, n.kind, n.text, nm.message_row_id
        FROM notifications AS n
        LEFT JOIN notification_messages AS nm ON nm.notification_id = n.id
        WHERE n.status = 'awaiting_confirmation'
        ORDER BY n.rowid, nm.message_row_id
    """):
        notification = notifications.get(row["id"])
        if notification is None:
            notification = dict(row)
            del notification["message_row_id"]
            notification["mail_ids"] = []
            notifications[row["id"]] = notification
        if row["message_row_id"] is not None:
            notification["mail_ids"].append(row["message_row_id"])
    return list(notifications.values())


def resolve_uncertain_notification(db, notification_id, *, received):
    status = "sent" if received else "pending"
    result = "operator_confirmed_received" if received else "operator_confirmed_not_received"
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'notifications'").fetchone():
        with db:
            row = db.execute("""
                UPDATE notifications SET status = ?, next_attempt = 0, last_result = ?
                WHERE id = ? AND status = 'awaiting_confirmation'
                RETURNING id, account_id, status, attempts, next_attempt, last_result
            """, (status, result, notification_id)).fetchone()
        if row is not None:
            return dict(row)
    raise ValueError("해당 ID의 수신 확인 대기 알림이 없습니다.")


def claim_notification(db, account_id, now, *, hold_uncertain=False):
    stamp = int(now.timestamp())
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT id, text, attempts FROM notifications
            WHERE account_id = ? AND status = 'pending' AND next_attempt <= ?
            ORDER BY rowid LIMIT 1
        """, (account_id, stamp)).fetchone()
        if row is not None:
            db.execute("""
                UPDATE notifications SET attempts = attempts + 1, status = ?, next_attempt = ?
                WHERE id = ?
            """, ("sending" if hold_uncertain else "pending",
                  0 if hold_uncertain else stamp + CLAIM_SECONDS, row["id"]))
    return row


def retry_delay(header):
    if header.isascii() and header.isdecimal() and len(header) < 9:
        return int(header)
    try:
        stamp = parsedate_to_datetime(header).timestamp()
        return max(0, int(stamp - datetime.now(timezone.utc).timestamp()))
    except (ValueError, OverflowError, OSError):
        return 0


def make_webhook(url, *, ca_file=None, flow_token=None):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("MESSENGER_WEBHOOK_URL에 승인된 HTTPS 웹훅 주소를 지정하세요.")
    flow_headers = {}
    if parsed.hostname == "api.flow.team" and parsed.path.startswith("/webhook/"):
        _, _, hook_id, *service = parsed.path.split("/")
        if not hook_id or service != ["service"] or parsed.port not in (None, 443):
            raise ValueError("FLOW 커스텀 웹훅의 /webhook/{hookId}/service 주소를 지정하세요.")
        if not flow_token or not flow_token.isascii() or not flow_token.isprintable() or any(
            character.isspace() for character in flow_token
        ):
            raise ValueError("FLOW 웹훅 토큰을 flow_webhook_token 또는 FLOW_WEBHOOK_TOKEN으로 지정하세요.")
        flow_headers["x-flow-webhook-token"] = flow_token
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    context = ssl.create_default_context()
    if ca_file:
        context.load_verify_locations(cafile=ca_file)
    hostname, port = parsed.hostname, parsed.port

    def send(notification_id, text):
        conn = http.client.HTTPSConnection(hostname, port, context=context, timeout=10)
        try:
            conn.request("POST", path, body=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json", "Idempotency-Key": notification_id,
                                  **flow_headers})
            response = conn.getresponse()
            return response.status, retry_delay(response.getheader("Retry-After", ""))
        finally:
            conn.close()

    return send


def dispatch_due(db, account_id, send, clock=lambda: datetime.now(timezone.utc), *, text_limit=None,
                 render_mail=None, render_digest=None, hold_uncertain=False, emit=None):
    queue_summaries(db, account_id, clock(), text_limit, render_mail=render_mail,
                    render_digest=render_digest, emit=emit)
    counts = {"sent": 0, "retry": 0, "failed": 0}
    if hold_uncertain:
        counts["awaiting_confirmation"] = 0
    claimed_status = "sending" if hold_uncertain else "pending"
    for _ in range(20):
        now = clock()
        if not during_work_hours(now):
            break
        row = claim_notification(db, account_id, now, hold_uncertain=hold_uncertain)
        if row is None:
            break
        attempt = row["attempts"] + 1
        if not during_work_hours(clock()):
            with db:
                db.execute("""
                    UPDATE notifications SET attempts = ?, status = 'pending', next_attempt = 0
                    WHERE id = ? AND attempts = ? AND status = ?
                """, (attempt - 1, row["id"], attempt, claimed_status))
            break
        if emit is not None:
            mail_ids = [entry["message_row_id"] for entry in db.execute("""
                SELECT message_row_id FROM notification_messages
                WHERE notification_id = ? ORDER BY message_row_id
            """, (row["id"],))]
            emit("send_attempt", notification_id=row["id"], mail_ids=mail_ids, attempt=attempt)
        started = perf_counter()
        try:
            status, retry_after = send(row["id"], row["text"])
        except (OSError, http.client.HTTPException):
            status, retry_after = 0, 0

        if 200 <= status < 300:
            state, counter = "sent", "sent"
        elif status in (0, 408) or 500 <= status < 600:
            state, counter = (("awaiting_confirmation", "awaiting_confirmation") if hold_uncertain
                              else ("pending", "retry"))
        elif status == 429:
            state, counter = "pending", "retry"
        else:
            state, counter = "failed", "failed"
        delay = max(retry_after, min(900, 15 * 2 ** min(attempt - 1, 6)))
        with db:
            db.execute("""
                UPDATE notifications SET status = ?, next_attempt = ?, last_result = ?
                WHERE id = ? AND attempts = ? AND status = ?
            """, (state, int(clock().timestamp()) + delay if state == "pending" else 0,
                  str(status) if status else "transport_error", row["id"], attempt, claimed_status))
        if emit is not None:
            emit("send_result", notification_id=row["id"], mail_ids=mail_ids, attempt=attempt,
                 status=state, status_code=status or None, duration_ms=elapsed_ms(started),
                 result=str(status) if status else "transport_error")
        counts[counter] += 1
    return counts
