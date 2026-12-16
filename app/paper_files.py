"""Central filename, identity, and downloaded-file validation rules."""
import hashlib
import re
import unicodedata
from pathlib import Path

from app.utils import AgentError

MAX_FILENAME_BYTES = 240


def clean_component(value, missing):
    text = str(value).strip() if value is not None else ""
    if not text or text.upper() == "NA":
        return missing
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "-", text)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"-+", "-", text).strip(" .-") or missing


def truncate_bytes(text, budget):
    return text.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore").rstrip(" .-")


def build_paper_filename(year, first_author, title, journal, extension, *, suffix=""):
    extension = extension.lower().lstrip(".")
    if extension not in {"pdf", "caj"}:
        raise AgentError("Unsupported paper extension; expected PDF or CAJ.")
    year = clean_component(year, "年份未知")
    author = clean_component(first_author, "作者未知")
    journal = clean_component(journal, "期刊未知")
    title = clean_component(title, "标题未知")
    tail = f"-{suffix}" if suffix else ""
    # Limit anomalously long identifiers while reserving most bytes for the title.
    year, author, journal = truncate_bytes(year, 24), truncate_bytes(author, 48), truncate_bytes(journal, 72)
    fixed = f"{year}-{author}--{journal}{tail}.{extension}"
    title = truncate_bytes(title, MAX_FILENAME_BYTES - len(fixed.encode("utf-8")))
    return f"{year}-{author}-{title}-{journal}{tail}.{extension}"


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def doi_key(value):
    text = str(value or "").strip()
    return "" if text.upper() == "NA" else re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", text, flags=re.I).casefold()


def same_paper(left, right):
    a, b = doi_key(left.get("doi")), doi_key(right.get("doi"))
    if a and b:
        return a == b
    a, b = left.get("paper_id"), right.get("paper_id")
    if a and b and a == b:
        return True
    fields = ("title", "first_author", "year")
    return all(left.get(field) and right.get(field) and normalized(left[field]) == normalized(right[field]) for field in fields)


class InvalidPaper(AgentError):
    pass


def validate_paper_file(path):
    path = Path(path)
    if not path.is_file():
        raise InvalidPaper("file_missing")
    size = path.stat().st_size
    with path.open("rb") as stream:
        header = stream.read(4096)
        stream.seek(max(0, size - 4096))
        trailer = stream.read()
    text = header.lstrip(b"\xef\xbb\xbf\x00 \r\n\t").lower()
    if text.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<?xml", b"{", b"[")) or b"<html" in text[:1024]:
        raise InvalidPaper("authentication_or_error_page")
    if size < 1024:
        raise InvalidPaper("file_too_small")
    if header.startswith(b"%PDF-"):
        if b"%%EOF" not in trailer:
            raise InvalidPaper("incomplete_pdf")
        file_type = "pdf"
    elif header.startswith((b"CAJ\x00", b"HN\x00", b"KDH ")):
        # Recognize original CAJ-family containers; no conversion/decryption.
        file_type = "caj"
    else:
        raise InvalidPaper("unsupported_file_signature")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"file_type": file_type, "file_size": size, "sha256": digest.hexdigest()}


def available_filename(directory, paper, extension):
    for number in range(1, 10000):
        name = build_paper_filename(paper.year, paper.first_author, paper.title, paper.journal, extension,
                                    suffix="" if number == 1 else str(number))
        if not (directory / name).exists() and not (directory / name).is_symlink():
            return name
    raise AgentError("Unable to allocate a unique paper filename.")
