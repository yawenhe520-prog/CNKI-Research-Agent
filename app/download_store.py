"""Durable per-task progress and a single global copy of each paper."""
import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.models import Paper
from app.paper_files import InvalidPaper, same_paper, validate_paper_file
from app.selection import DOWNLOAD_FIELDS, write_table
from app.utils import AgentError, ROOT, write_private_json

DATA_ROOT = ROOT / "data"
STATUSES = {"pending", "downloading", "downloaded", "skipped", "failed", "manual_action_required", "manual_download_required", "already_exists"}


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def download_lock(data_root=DATA_ROOT):
    data_root.mkdir(parents=True, exist_ok=True)
    with (data_root / "download.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentError("Another download/export process is using the library. Finish it before starting another.") from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


class Manifest:
    def __init__(self, task):
        self.path = task / "download_manifest.json"
        self.records = json.loads(self.path.read_text())["papers"] if self.path.is_file() else {}

    def update(self, paper, **values):
        record = self.records.setdefault(paper.paper_id, {
            "paper_id": paper.paper_id, "selected": False, "download_status": "pending", "attempt_count": 0,
        })
        if "download_status" in values and values["download_status"] not in STATUSES:
            raise AgentError("Invalid download status.")
        record.update(values)
        record["paper"] = paper.model_dump()
        write_private_json(self.path, {"version": 1, "updated_at": now(), "papers": self.records})
        return record


def valid_stored_file(record):
    try:
        if not record.get("local_file_path") or not record.get("sha256"):
            return False
        metadata = validate_paper_file(record["local_file_path"])
        return metadata["sha256"] == record["sha256"] and metadata["file_size"] == record.get("file_size")
    except (InvalidPaper, OSError):
        return False


class Library:
    def __init__(self, data_root=DATA_ROOT):
        self.root = data_root
        self.path = data_root / "library.json"
        self.rows = json.loads(self.path.read_text())["papers"] if self.path.is_file() else []

    def find(self, paper):
        matches = [row for row in self.rows if same_paper(paper.model_dump(), row)]
        if len(matches) > 1:
            raise AgentError("Ambiguous duplicate identity in the global library; resolve the duplicate entries before downloading.")
        return matches[0] if matches and valid_stored_file(matches[0]) else None

    def register(self, paper, record, task):
        existing = next((row for row in self.rows if same_paper(paper.model_dump(), row)), None)
        if existing is None:
            existing = paper.model_dump()
            self.rows.append(existing)
        # Keep all known metadata; never replace observed metadata with NA.
        existing.update({key: value for key, value in paper.model_dump().items() if value is not None})
        existing.update({key: record.get(key) for key in DOWNLOAD_FIELDS + ["sha256"]})
        existing["research_topic"] = paper.search_topic
        existing["search_id"] = task.name
        for column, value in (("research_topics", paper.search_topic), ("search_ids", task.name)):
            previous = existing.get(column, "").split(";")
            existing[column] = ";".join(dict.fromkeys(item for item in previous + [value] if item))
        self.root.mkdir(parents=True, exist_ok=True)
        write_private_json(self.path, {"version": 1, "papers": self.rows, "updated_at": now()})
        return existing

    def export(self):
        columns = list(Paper.model_fields) + [key for key in DOWNLOAD_FIELDS if key not in Paper.model_fields]
        columns += ["research_topic", "search_id", "research_topics", "search_ids", "sha256"]
        self.root.mkdir(parents=True, exist_ok=True)
        write_table(self.root / "library.xlsx", "Library", columns, [row for row in self.rows if valid_stored_file(row)])


def link_paper(task, record):
    directory = task / "papers"
    directory.mkdir(exist_ok=True)
    source = Path(record["local_file_path"]).resolve()
    destination = directory / source.name
    if destination.is_symlink() and destination.resolve() == source:
        return
    if destination.exists() or destination.is_symlink():
        # Never replace a user's file or a reference to another paper.
        raise AgentError("Task paper link collides with an existing file; the global paper is preserved.")
    destination.symlink_to(os.path.relpath(source, directory))
