"""Persist completed records after every paper; pending papers are retried."""
import json

from app.models import Paper
from app.utils import write_private_json


def save_checkpoint(task, papers, completed_ids):
    write_private_json(task / "checkpoint.json", {
        "papers": [paper.model_dump() for paper in papers],
        "completed_ids": sorted(completed_ids),
    })


def resume_checkpoint(task):
    path = task / "checkpoint.json"
    if not path.is_file():
        return [], set()
    data = json.loads(path.read_text(encoding="utf-8"))
    completed = set(data["completed_ids"])
    papers = [Paper.model_validate(row) for row in data["papers"] if row.get("paper_id") in completed]
    return papers, {paper.paper_id for paper in papers}
