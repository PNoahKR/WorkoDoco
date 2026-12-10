from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from mail_search import Hit, MAX_DOCUMENT_BYTES


@dataclass(frozen=True)
class SelectedDocument:
    source: Path
    digest: str
    reference: bytes
    copy: bool


def source_bytes(source: Path, expected_digest: str) -> bytes:
    if source.resolve() != source or not source.is_file():
        raise ValueError(f"선택한 문서를 읽을 수 없습니다. 미리보기를 갱신하세요. ({source})")
    with source.open("rb") as stream:
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES or sha256(data).hexdigest() != expected_digest:
        raise ValueError(f"검색 뒤에 문서가 바뀌었습니다. 미리보기를 갱신하세요. ({source})")
    return data


def selected_document(mail_id: int, hit: Hit, copy: bool) -> SelectedDocument:
    source = hit.source.path
    digest = hit.file_sha256
    if digest is None:
        raise ValueError(f"선택한 문서의 색인 버전을 확인할 수 없습니다. ({source})")
    source_bytes(source, digest)
    provenance = {
        "mail_id": mail_id,
        "source_path": str(source),
        "file_name": source.name,
        "sha256": digest,
        "location": hit.location,
        "excerpt": hit.excerpt,
    }
    reference = (json.dumps(provenance, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return SelectedDocument(source, digest, reference, copy)


def managed_directory(path: Path) -> Path:
    path.mkdir(exist_ok=True)
    if path.resolve() != path or not path.is_dir():
        raise ValueError(f"업무 폴더의 하위 경로를 사용할 수 없습니다. ({path})")
    return path


def same_artifact(path: Path, data: bytes) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISREG(info.st_mode) and info.st_size == len(data):
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").digest() == sha256(data).digest():
                return True
    raise ValueError(f"다른 내용의 파일이 이미 있습니다. 기존 파일을 확인하세요. ({path})")


def publish_file(path: Path, data: bytes) -> None:
    if same_artifact(path, data):
        return

    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".work-export-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(staged, path)
        except FileExistsError:
            if not same_artifact(path, data):
                raise
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def reading_copy(mail: dict) -> bytes:
    headers = [("메일 번호", str(mail["id"]))]
    if mail.get("account_id"):
        headers.append(("계정", mail["account_id"]))
    headers.extend((("보낸 사람", mail["sender"]), ("제목", mail["subject"])))
    if mail.get("received_at"):
        headers.append(("수신 시각", mail["received_at"]))
    else:
        headers.append(("최초 수집 시각", mail["first_seen_at"]))
    headers.append(("보낸 시각 (원문 Date)", mail["date_header"] or "확인할 수 없음"))
    lines = [f"{label}: {' '.join(value.split())}" for label, value in headers]
    return ("\n".join(lines) + "\n\n" + mail["body"]).encode("utf-8")


def save_work_folder(root: Path, work_id: str, mail: dict, selections: list[tuple[Hit, bool]]) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", work_id):
        raise ValueError("업무 ID는 영문 또는 숫자로 시작하고 영문, 숫자, 밑줄, 하이픈을 사용해 64자 이내로 입력하세요.")

    mail_id = mail["id"]
    documents = [selected_document(mail_id, hit, copy) for hit, copy in selections]
    text = reading_copy(mail)
    raw = mail["raw_message"]
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    work_folder = managed_directory(root / f"work-{work_id}")
    mail_folder = managed_directory(work_folder / f"mail-{mail_id}")
    text_path = mail_folder / "message.txt"
    eml_path = mail_folder / "message.eml"

    same_artifact(text_path, text)
    if raw is not None:
        same_artifact(eml_path, raw)
    publish_file(text_path, text)
    if raw is not None:
        publish_file(eml_path, raw)

    saved_documents = []
    for document in documents:
        copy_path = None
        if document.copy:
            data = source_bytes(document.source, document.digest)
            copies = managed_directory(mail_folder / "documents")
            version = managed_directory(copies / document.digest)
            copy_path = version / document.source.name
            publish_file(copy_path, data)

        references = managed_directory(mail_folder / "references")
        reference_path = references / (sha256(document.reference).hexdigest() + ".json")
        publish_file(reference_path, document.reference)
        saved_documents.append({"reference": str(reference_path), "copy": str(copy_path) if copy_path else None})

    return {
        "work_folder": str(work_folder),
        "text": str(text_path),
        "eml": str(eml_path) if raw is not None else None,
        "documents": saved_documents,
    }
