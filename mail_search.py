"""Retrieve local mail and document passages with SQLite FTS5."""

from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import file_digest, sha256
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import unicodedata
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

try:
    from pypdfium2 import PdfDocument, PdfiumError
except (ImportError, OSError):
    PdfDocument = None

try:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
except ModuleNotFoundError:
    PdfReader = None


FILE_TYPES = {".txt", ".md", ".docx", ".pdf"}
INDEX_DIR = Path(".mail-agent/search")
INDEX_FORMAT = "1"
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
CHUNK_SIZE = 800
CHUNK_OVERLAP = 100
IGNORED_DIRS = {".git", ".mail-agent", "__pycache__"}
COMMON_TERMS = {
    "업무", "요청", "관련", "메일", "문서", "문서를", "자료", "자료를", "파일", "파일을",
    "사용하는", "사용할", "알려줘", "알려주세요", "찾아줘", "찾아주세요", "보여줘",
    "보여주세요", "뭐야", "어떻게", "the", "please",
}
REQUEST_STOP_WORDS = COMMON_TERMS | {
    "아래", "문의", "문의내용", "확인", "확인요청", "부탁", "부탁드리", "부탁드립니다", "내용", "대한",
    "요청드립니다", "요청드리", "드립니다", "회신", "제출", "확보", "지원", "제공", "작성",
    "전달", "송부", "송부하오니", "검토", "해당", "있으면", "없으면", "주시기", "주세요",
    "그것", "만들어서", "제공해주시고", "작성하신", "기능", "처리", "방식", "양식", "안내",
    "고객사", "담당자", "매니저", "매니저님", "담당", "기한", "까지", "이내", "지난", "오늘", "내일", "위한",
    "fw", "fwd", "re", "subject", "cc", "from", "to",
}
REQUEST_CONCEPTS = (
    ("마스킹", "비식별", "가림 처리"),
    ("이관", "마이그레이션", "migration"),
    ("암호화", "암복호화", "암/복호화", "암·복호화", "encryption"),
    ("구성도", "아키텍처", "아키텍쳐", "architecture", "데이터 흐름도", "data flow diagram"),
    ("법인카드", "법인 카드", "corporate card"),
    ("신청서", "신청 양식", "신청양식", "신청 서식", "application form"),
)
WORD = re.compile(r"[가-힣]+|[^\W_가-힣]+")
HANGUL = re.compile(r"[가-힣]{2,}")
REQUEST_HEADER = re.compile(r"^(?:subject|from|sent|to|cc|제목|보낸\s*사람|받는\s*사람|참조)\s*[:：]", re.I)
REQUEST_PARTICLE = re.compile(r"(?:으로부터|으로|에서|에게|께서|까지|에는|에|의|을|를|은|는|이|가|과|와|도)$")
REQUEST_TIME = re.compile(r"(?:[월화수목금토일]요일|\d+(?:시|분|일|월|년))(?:까지)?$")
DOCUMENT_REQUEST = re.compile(r"문서|가이드|매뉴얼|메뉴얼|안내서|양식|파일|\b(?:guide|manual|document)\b")
FOLDER_VERSION = re.compile(r"v(\d+(?:\.\d+){1,3})(?![.\d])", re.I)
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
WORD_XML = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(frozen=True)
class Source:
    kind: str
    title: str
    path: Path
    mail_id: int | None = None
    sender: str = ""
    date: str = ""


@dataclass(frozen=True)
class Hit:
    source: Source
    location: str
    excerpt: str
    duplicate_paths: tuple[Path, ...] = ()
    file_sha256: str | None = None


@dataclass(frozen=True)
class RequestTerms:
    required: tuple[re.Pattern, ...]
    optional: tuple[re.Pattern, ...]


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def hangul_pairs(text):
    return " koreanboundary ".join(
        " ".join(word[index:index + 2] for index in range(len(word) - 1))
        for word in HANGUL.findall(text)
    )


def display_text(text):
    return " ".join(CONTROLS.sub(" ", text).split())


def chunks(text):
    text = display_text(text)
    start = 0
    while start < len(text):
        end = start + CHUNK_SIZE
        if end < len(text):
            break_at = text.rfind(" ", end - 80, end)
            if break_at >= 0:
                end = break_at
        yield text[start:end].strip()
        if end >= len(text):
            break
        start = end - CHUNK_OVERLAP


@contextmanager
def read_mail_db(path):
    if not path.is_file():
        raise ValueError("검색할 메일 DB 파일을 찾을 수 없습니다. --db로 SQLite 파일을 지정하세요.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'").fetchone():
            raise ValueError("메일 DB에 messages 테이블이 없습니다.")
        yield db


def read_mail(path, mail_id, *, include_original=False, include_work=False, include_receipt=False):
    with read_mail_db(path) as db:
        join = ""
        work = ""
        if include_work:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_work'").fetchone():
                join = "LEFT JOIN message_work w ON w.message_id = m.id"
                work = ", w.requests_json, w.assignees_json, w.deadlines_json"
            else:
                work = ", NULL AS requests_json, NULL AS assignees_json, NULL AS deadlines_json"
        original = ""
        receipt = ""
        if include_original or include_work or include_receipt:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(messages)")}
        if include_receipt:
            account = "m.account_id" if "account_id" in columns else "NULL AS account_id"
            received = "m.received_at" if "received_at" in columns else "NULL AS received_at"
            receipt = f", {account}, {received}"
        if include_original or include_work:
            if "raw_message" not in columns:
                original = ", NULL AS raw_message"
            elif join and not include_original:
                original = ", CASE WHEN w.message_id IS NULL THEN m.raw_message END AS raw_message"
            else:
                original = ", m.raw_message"
        row = db.execute(f"""
            SELECT m.id, m.subject, m.sender, m.date_header, m.first_seen_at, m.body, m.summary
                   {original}{work}{receipt}
            FROM messages m {join} WHERE m.id = ?
        """, (mail_id,)).fetchone()
    if row is None:
        raise ValueError("지정한 번호의 메일을 찾을 수 없습니다.")
    return dict(row)


def pdf_pages(path, pdftotext):
    if PdfDocument is not None:
        pages = []
        try:
            with closing(PdfDocument(path)) as document:
                for page in document:
                    with closing(page), closing(page.get_textpage()) as textpage:
                        pages.append(textpage.get_text_bounded())
        except PdfiumError as error:
            raise ValueError("PDF 파일이 손상되었거나 잠겨 있습니다") from error
        return pages
    if pdftotext is not None:
        result = subprocess.run(
            [pdftotext, "-enc", "UTF-8", str(path), "-"], capture_output=True,
            timeout=30, check=True,
        )
        return result.stdout.decode("utf-8", errors="replace").split("\f")
    if PdfReader is None:
        raise ValueError("PDF 추출에는 pypdfium2, pypdf 또는 pdftotext가 필요합니다")
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream)
            return [page.extract_text() or "" for page in reader.pages]
    except PdfReadError as error:
        raise ValueError("PDF 파일이 손상되었거나 잠겨 있습니다") from error


def document_sections(path, pdf_reader):
    if path.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError("25MB를 초과합니다")
    if path.suffix.lower() == ".docx":
        with ZipFile(path) as archive:
            entry = archive.getinfo("word/document.xml")
            if entry.file_size > MAX_DOCUMENT_BYTES:
                raise ValueError("압축 해제한 문서가 25MB를 초과합니다")
            root = ElementTree.fromstring(archive.read(entry))
        paragraphs = [
            "".join(part.text or "" for part in para.iter(WORD_XML + "t"))
            for para in root.iter(WORD_XML + "p")
        ]
        yield "문서 본문", "\n".join(paragraphs)
    elif path.suffix.lower() == ".pdf":
        pages = pdf_pages(path, pdf_reader)
        if not any(page.strip() for page in pages):
            raise ValueError("추출할 텍스트가 없습니다(스캔본은 OCR 필요)")
        for number, page in enumerate(pages, 1):
            if page.strip():
                yield f"{number}쪽", page
    else:
        data = path.read_bytes()
        for encoding in ("utf-8-sig", "cp949"):
            try:
                yield "문서 본문", data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("UTF-8 또는 CP949 텍스트로 읽을 수 없습니다")


def document_paths(root):
    def under_root(path):
        try:
            return path.resolve() == path and not path.is_symlink()
        except (OSError, RuntimeError):
            return False

    for directory, folders, names in os.walk(root):
        parent = Path(directory)
        folders[:] = sorted(name for name in folders
                            if name not in IGNORED_DIRS and under_root(parent / name))
        for name in sorted(names):
            path = parent / name
            if not name.startswith("~$") and path.suffix.lower() in FILE_TYPES and under_root(path):
                yield path


def search_index_path(mail_db, documents_dir):
    mail_path = os.path.normcase(str(mail_db.resolve()))
    docs_path = os.path.normcase(str(documents_dir.resolve())) if documents_dir is not None else ""
    scope = sha256("\0".join((INDEX_FORMAT, mail_path, docs_path)).encode("utf-8")).hexdigest()[:24]
    return INDEX_DIR / f"{scope}.sqlite3"


def open_search_index(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    index = sqlite3.connect(path, timeout=30)
    index.row_factory = sqlite3.Row
    try:
        index.executescript("""
            CREATE TABLE IF NOT EXISTS index_scope (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                scope TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                source_key TEXT NOT NULL,
                title TEXT NOT NULL,
                path TEXT NOT NULL,
                mail_id INTEGER,
                sender TEXT NOT NULL,
                date TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                file_hash TEXT,
                content_hash TEXT,
                error TEXT,
                UNIQUE (kind, source_key)
            );
            CREATE INDEX IF NOT EXISTS sources_by_file_hash ON sources(file_hash);
            CREATE TABLE IF NOT EXISTS passage_locations (
                id INTEGER PRIMARY KEY,
                source_id INTEGER NOT NULL REFERENCES sources(id),
                location TEXT NOT NULL,
                excerpt TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS locations_by_source ON passage_locations(source_id);
            CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(
                title, body, title_pairs, body_pairs, tokenize = 'unicode61'
            );
        """)
    except sqlite3.Error:
        index.close()
        raise
    return index


def clear_passages(index, source_id):
    index.execute("DELETE FROM passages WHERE rowid IN (SELECT id FROM passage_locations WHERE source_id = ?)",
                  (source_id,))
    index.execute("DELETE FROM passage_locations WHERE source_id = ?", (source_id,))


def save_source(index, source, key, fingerprint, excerpts, *, file_hash=None, content_hash=None, error=None):
    source_id = index.execute("""
        INSERT INTO sources (kind, source_key, title, path, mail_id, sender, date,
                             fingerprint, file_hash, content_hash, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (kind, source_key) DO UPDATE SET
            title = excluded.title, path = excluded.path, mail_id = excluded.mail_id,
            sender = excluded.sender, date = excluded.date, fingerprint = excluded.fingerprint,
            file_hash = excluded.file_hash, content_hash = excluded.content_hash, error = excluded.error
        RETURNING id
    """, (source.kind, key, source.title, str(source.path), source.mail_id, source.sender, source.date,
          fingerprint, file_hash, content_hash, error)).fetchone()[0]
    clear_passages(index, source_id)
    title = normalized(source.title)
    title_words = " ".join(WORD.findall(title))
    title_pairs = hangul_pairs(title)
    for location, excerpt in excerpts:
        passage_id = index.execute("""
            INSERT INTO passage_locations (source_id, location, excerpt) VALUES (?, ?, ?)
        """, (source_id, location, excerpt)).lastrowid
        words = normalized(excerpt)
        index.execute("INSERT INTO passages (rowid, title, body, title_pairs, body_pairs) VALUES (?, ?, ?, ?, ?)",
                      (passage_id, title_words, " ".join(WORD.findall(words)), title_pairs, hangul_pairs(words)))


def section_excerpts(sections):
    for location, content in sections:
        for part, excerpt in enumerate(chunks(content), 1):
            yield f"{location} 구간 {part}", excerpt


def remove_missing(index, previous):
    for row in previous.values():
        clear_passages(index, row["id"])
        index.execute("DELETE FROM sources WHERE id = ?", (row["id"],))


def refresh_mail(index, mail_db):
    previous = {row["source_key"]: row for row in index.execute("SELECT * FROM sources WHERE kind = '메일'")}
    with read_mail_db(mail_db) as mail:
        mail.execute("BEGIN")
        for row in mail.execute("""
            SELECT id, account_id, uidl, subject, sender, date_header, first_seen_at,
                   CASE WHEN body = '' THEN summary ELSE NULL END AS summary_only
            FROM messages ORDER BY id
        """):
            key = str(row["id"])
            old = previous.pop(key, None)
            fingerprint = sha256(repr(tuple(row)).encode("utf-8")).hexdigest()
            if old is not None and old["fingerprint"] == fingerprint:
                continue
            if row["summary_only"] is None:
                body = mail.execute("SELECT body FROM messages WHERE id = ?", (row["id"],)).fetchone()[0]
                sections = [("본문", body)]
            elif row["summary_only"]:
                sections = [("저장 요약", row["summary_only"])]
            else:
                sections = [("메일 제목", row["subject"])]
            source = Source("메일", row["subject"], mail_db, row["id"], row["sender"],
                            row["date_header"] or row["first_seen_at"])
            save_source(index, source, key, fingerprint, section_excerpts(sections))
    remove_missing(index, previous)


def document_fingerprint(stat, backend):
    return f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_ino}:{backend}"


def refresh_documents(index, root):
    previous = {row["source_key"]: row for row in index.execute("SELECT * FROM sources WHERE kind = '문서'")}
    pdf_reader = shutil.which("pdftotext")
    pdf_backend = "pdfium" if PdfDocument is not None else (pdf_reader or ("pypdf" if PdfReader else "none"))
    for path in document_paths(root):
        key = os.path.normcase(str(path))
        old = previous.pop(key, None)
        source = Source("문서", path.stem, path)
        suffix = path.suffix.lower()
        backend = pdf_backend if suffix == ".pdf" else suffix
        fingerprint = ""
        try:
            stat = path.stat()
            fingerprint = document_fingerprint(stat, backend)
            if old is not None and old["fingerprint"] == fingerprint:
                continue
            if stat.st_size > MAX_DOCUMENT_BYTES:
                raise ValueError("25MB를 초과합니다")
            with path.open("rb") as stream:
                file_hash = f"{suffix}:{backend}:{file_digest(stream, 'sha256').hexdigest()}"
            known = index.execute("""
                SELECT id, content_hash FROM sources
                WHERE file_hash = ? AND content_hash IS NOT NULL ORDER BY id LIMIT 1
            """, (file_hash,)).fetchone()
            if known is not None:
                content_hash = known["content_hash"]
                excerpts = index.execute("""
                    SELECT location, excerpt FROM passage_locations WHERE source_id = ? ORDER BY id
                """, (known["id"],)).fetchall()
            else:
                sections = list(document_sections(path, pdf_reader))
                text = display_text(" ".join(content for _, content in sections))
                if not text:
                    raise ValueError("추출할 텍스트가 없습니다")
                content_hash = sha256(unicodedata.normalize("NFC", text).encode("utf-8")).hexdigest()
                excerpts = section_excerpts(sections)
            if document_fingerprint(path.stat(), backend) != fingerprint:
                raise ValueError("색인 중 문서가 바뀌었습니다. 다음 검색에서 다시 확인합니다")
        except ValueError as error:
            save_source(index, source, key, fingerprint, (), error=str(error))
        except (BadZipFile, ElementTree.ParseError, KeyError):
            save_source(index, source, key, fingerprint, (), error="문서 내용을 읽을 수 없습니다")
        except (OSError, subprocess.SubprocessError):
            save_source(index, source, key, "", (), error="문서 내용을 읽을 수 없습니다")
        else:
            if old is not None and known is not None and known["id"] == old["id"] and old["path"] == str(path):
                index.execute("UPDATE sources SET fingerprint = ? WHERE id = ?", (fingerprint, old["id"]))
            else:
                save_source(index, source, key, fingerprint, excerpts, file_hash=file_hash,
                            content_hash=content_hash)
    remove_missing(index, previous)


def match_query(query):
    words = list(dict.fromkeys(word for word in WORD.findall(normalized(query)) if len(word) >= 2))
    words = [word for word in words if word not in COMMON_TERMS] or words
    words = words[:20]
    return fts_expression(words), words


def fts_expression(words):
    # Longer Hangul phrases require adjacent bigrams from the same original word.
    phrases = [f'{{title body}} : "{word}"' for word in words]
    pairs = [" ".join(word[i:i + 2] for i in range(len(word) - 1))
             for word in words if HANGUL.fullmatch(word)]
    phrases.extend(f'{{title_pairs body_pairs}} : "{phrase}"' for phrase in pairs)
    return " OR ".join(phrases)


def term_pattern(aliases):
    expressions = []
    for term in aliases:
        expression = re.escape(term)
        if term[0].isascii():
            expression = rf"(?<![a-z0-9]){expression}(?![a-z0-9])"
        expressions.append(expression)
    return re.compile("|".join(expressions), re.I)


def request_search_terms(requests):
    criteria = []
    query_words = {}
    for sentence in requests:
        sentence = normalized(sentence).strip()
        if REQUEST_HEADER.match(sentence):
            continue
        concepts = [(group, pattern) for group in REQUEST_CONCEPTS
                    if (pattern := term_pattern(group)).search(sentence)]
        optional = {}
        for word in WORD.findall(sentence):
            if word in REQUEST_STOP_WORDS or REQUEST_TIME.fullmatch(word) or word.isdecimal():
                continue
            if HANGUL.fullmatch(word):
                stem = REQUEST_PARTICLE.sub("", word)
                word = stem if len(stem) >= 2 else word
            if len(word) >= 2 and word not in REQUEST_STOP_WORDS and not any(
                pattern.search(word) or any(word in alias for alias in group)
                for group, pattern in concepts
            ):
                optional[word] = None
        if len(concepts) + len(optional) < 2:
            continue
        for group, _ in concepts:
            for alias in group:
                query_words.update(dict.fromkeys(word for word in WORD.findall(alias) if len(word) >= 2))
        query_words.update(optional)
        criteria.append(RequestTerms(tuple(pattern for _, pattern in concepts),
                                     tuple(term_pattern((word,)) for word in optional)))
    return fts_expression(list(query_words)[:120]), criteria


def supporting_excerpt(excerpt, criteria):
    """Find a short body passage that supports one request on its own."""
    best = None
    for rule in criteria:
        required = [list(pattern.finditer(excerpt)) for pattern in rule.required]
        if not all(required):
            continue
        optional = [list(pattern.finditer(excerpt)) for pattern in rule.optional]
        groups = required + optional
        starts = sorted({match.start() for matches in groups for match in matches})
        for start in starts:
            covered = [
                any(match.start() >= start and match.end() <= start + 220 for match in matches)
                for matches in groups
            ]
            coverage = sum(covered)
            if coverage < 2 or not all(covered[:len(required)]):
                continue
            if best is None or coverage > best[0]:
                left = max(0, start - 28)
                right = start + 245
                snippet = ("…" if left else "") + excerpt[left:right].strip()
                best = coverage, snippet + ("…" if right < len(excerpt) else "")
    return best


def short_excerpt(text, words):
    if len(text) <= 280:
        return text
    folded = normalized(text)
    positions = [folded.find(word) for word in words]
    first = min((position for position in positions if position >= 0), default=0)
    start = max(0, first - 50)
    if start:
        boundary = text.rfind(" ", max(0, start - 20), start)
        if boundary != -1:
            start = boundary + 1
    return ("…" if start else "") + text[start:start + 280].rstrip() + (
        "…" if start + 280 < len(text) else ""
    )


def source_priority(source, document_request, words):
    if not document_request or source.kind != "문서":
        return 1, (0, 0, 0, 0)
    name_terms = set(WORD.findall(normalized(source.title)))
    matches = len(name_terms.intersection(words))
    priority = 0 if matches >= min(2, len(words)) else 1
    version = FOLDER_VERSION.search(str(source.path.parent))
    numbers = [int(number) for number in version[1].split(".")] if version else []
    return priority, tuple(-number for number in (numbers + [0] * 4)[:4])


def search_local(query, mail_db, documents_dir=None, limit=5, *, index_path=None,
                 documents_only=False, work_requests=None):
    if not 1 <= limit <= 50:
        raise ValueError("검색 결과 수는 1~50 사이여야 합니다.")
    expression, words = match_query(query)
    criteria = None
    if work_requests is not None:
        expression, criteria = request_search_terms(work_requests)
    if not words and not documents_only:
        raise ValueError("검색할 프로젝트명, 문서명 또는 업무 키워드를 입력하세요.")
    if documents_dir is not None and not documents_dir.is_dir():
        raise ValueError("지정한 문서 폴더가 존재하지 않거나 접근할 수 없습니다.")
    if not expression:
        return [], []
    mail_db = mail_db.resolve()
    root = documents_dir.resolve() if documents_dir is not None else None
    default_destination = search_index_path(mail_db, root)
    destination = index_path or default_destination
    if destination.resolve() == mail_db:
        raise ValueError("검색 인덱스는 메일 DB와 다른 SQLite 파일이어야 합니다.")
    best_passages = {}
    document_request = documents_only or bool(DOCUMENT_REQUEST.search(normalized(query)))
    with closing(open_search_index(destination)) as index, index:
        index.execute("BEGIN IMMEDIATE")
        scope = index.execute("SELECT scope FROM index_scope WHERE id = 1").fetchone()
        if scope is None:
            index.execute("INSERT INTO index_scope VALUES (1, ?)", (default_destination.stem,))
        elif scope["scope"] != default_destination.stem:
            raise ValueError("이 검색 인덱스의 메일 DB 또는 문서 폴더가 현재 검색 범위와 다릅니다.")
        if not documents_only:
            refresh_mail(index, mail_db)
        if root is not None:
            refresh_documents(index, root)
        indexed_sources = {row["id"]: row for row in index.execute("SELECT * FROM sources")}
        for source_id, location, excerpt, score in index.execute("""
            SELECT p.source_id, p.location, p.excerpt, bm25(passages, 7.0, 2.0, 2.0, 0.6)
            FROM passages
            JOIN passage_locations p ON p.id = passages.rowid
            JOIN sources s ON s.id = p.source_id
            WHERE passages MATCH ? AND (NOT ? OR s.kind = '문서')
            ORDER BY passages.rowid
        """, (expression, documents_only)):
            if criteria is not None:
                support = supporting_excerpt(excerpt, criteria)
                if support is None:
                    continue
                coverage, excerpt = support
            else:
                body = normalized(excerpt)
                body_terms = set(WORD.findall(body))
                coverage = sum(
                    word in body_terms or (bool(HANGUL.fullmatch(word)) and word in body)
                    for word in words
                )
                if documents_only and coverage < min(2, len(words)):
                    continue
            rank = (-coverage, score)
            if source_id not in best_passages or rank < best_passages[source_id][0]:
                best_passages[source_id] = (rank, location, excerpt)

    duplicate_sources = defaultdict(list)
    skipped = []
    for row in indexed_sources.values():
        if row["content_hash"]:
            duplicate_sources[row["content_hash"]].append(Path(row["path"]))
        if row["error"]:
            skipped.append((Path(row["path"]), row["error"]))

    ranked_hits = []
    for source_id, ((coverage, score), location, excerpt) in best_passages.items():
        row = indexed_sources[source_id]
        source = Source(row["kind"], row["title"], Path(row["path"]), row["mail_id"], row["sender"], row["date"])
        priority, version = source_priority(source, document_request, words)
        file_sha256 = row["file_hash"].rsplit(":", 1)[-1] if row["file_hash"] else None
        ranked_hits.append(((priority, coverage, score, version), source, row["content_hash"],
                            location, excerpt, file_sha256))
    ranked_hits.sort(key=lambda item: item[0])
    hits = []
    shown_content = set()
    for _, source, content_hash, location, excerpt, file_sha256 in ranked_hits:
        alternatives = ()
        if content_hash:
            if content_hash in shown_content:
                continue
            shown_content.add(content_hash)
            alternatives = tuple(sorted(path for path in duplicate_sources[content_hash] if path != source.path))
        hits.append(Hit(source, location, short_excerpt(excerpt, words), alternatives, file_sha256))
        if len(hits) == limit:
            break
    return hits, skipped
