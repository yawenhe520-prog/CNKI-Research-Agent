import json

import pytest
from openpyxl import load_workbook

from app.checkpoint import save_checkpoint
from app.models import Paper
from app.parser import ensure_paper_id
from app.selection import ensure_selection, parse_selected, read_selection, selection_values
from app.paper_files import MAX_FILENAME_BYTES, InvalidPaper, available_filename, build_paper_filename, same_paper, validate_paper_file
from app.utils import AgentError


def sample(title="数字经济与企业创新", **values):
    paper = Paper(**({"title": title, "first_author": "张三", "authors": "张三;李四", "year": 2025,
                     "journal": "财经研究", "search_topic": "数字经济", "search_keywords": "",
                     "source_type": "academic_journals_only", "filter_status": "qualified", "selected": True,
                     "detail_url": "https://kns.cnki.net/kcms2/article/abstract"} | values))
    ensure_paper_id(paper)
    return paper


def saved_task(task, papers):
    task.mkdir(exist_ok=True)
    save_checkpoint(task, papers, {p.paper_id for p in papers})
    return task


def synthetic_pdf(path):
    # Deliberately synthetic bytes for signature/integrity tests, not live acceptance.
    path.write_bytes(b"%PDF-1.4\n" + b" " * 1100 + b"\n%%EOF\n")
    return path


@pytest.mark.parametrize("value,expected", [(True, True), (" TRUE ", True), ("true", True), (False, False), ("FALSE", False), (None, False), ("", False)])
def test_selected_literal(value, expected):
    assert parse_selected(value) is expected


@pytest.mark.parametrize("value", [1, 0, "yes", "=TRUE()", "=1"])
def test_selected_rejects_ambiguous_values(value):
    with pytest.raises(AgentError):
        parse_selected(value)


def test_selection_qualified_only_and_preserves_false(tmp_path):
    keep, reject, unknown = sample(), sample("rejected", filter_status="rejected"), sample("uncertain", filter_status="uncertain")
    saved_task(tmp_path, [keep, reject, unknown])
    path = ensure_selection(tmp_path)
    assert selection_values(path) == {keep.paper_id: True}
    book = load_workbook(path)
    book.active["A2"] = False
    book.save(path)
    book.close()
    added = sample("newly qualified")
    saved_task(tmp_path, [keep, added, reject, unknown])
    ensure_selection(tmp_path, manifest={keep.paper_id: {"download_status": "downloaded"}})
    assert selection_values(path) == {keep.paper_id: False, added.paper_id: False}
    assert read_selection(tmp_path) == []


def test_unfinished_and_stale_review_records_not_downloadable(tmp_path):
    done, pending, stale = sample(), sample("unfinished"), sample("stale")
    save_checkpoint(tmp_path, [done, pending], {done.paper_id})
    (tmp_path / "review_status.json").write_text(json.dumps({"status": "completed"}))
    (tmp_path / "review_checkpoint.json").write_text(json.dumps({"papers": [p.model_dump() for p in (done, pending, stale)]}))
    ensure_selection(tmp_path)
    assert [p.paper_id for p in read_selection(tmp_path)] == [done.paper_id]


def test_excel_metadata_is_not_download_authority(tmp_path):
    paper = sample()
    saved_task(tmp_path, [paper])
    path = ensure_selection(tmp_path)
    book = load_workbook(path)
    book.active["M2"] = "https://example.invalid/changed"
    book.save(path)
    book.close()
    assert read_selection(tmp_path)[0].detail_url == paper.detail_url


def test_unknown_selected_id_is_rejected(tmp_path):
    saved_task(tmp_path, [sample()])
    path = ensure_selection(tmp_path)
    book = load_workbook(path)
    book.active["R2"] = "injected"
    book.save(path)
    book.close()
    with pytest.raises(AgentError, match="no longer qualified"):
        read_selection(tmp_path)


def test_filename_exact_and_missing_values():
    assert build_paper_filename(2025, "张三", "数字经济与企业创新", "财经研究", ".PDF") == "2025-张三-数字经济与企业创新-财经研究.pdf"
    assert build_paper_filename(None, None, "标题", None, "caj") == "年份未知-作者未知-标题-期刊未知.caj"


def test_filename_illegal_characters_and_byte_length(tmp_path):
    name = build_paper_filename(2025, " 张三 ", '标题/\\:*?"<>|\n\t尾部', "财经研究", "pdf")
    assert name == "2025-张三-标题-尾部-财经研究.pdf"
    name = build_paper_filename(2025, "张三", "中文" * 400, "财经研究", "pdf")
    assert len(name.encode()) <= MAX_FILENAME_BYTES
    assert name.startswith("2025-张三-") and name.endswith("-财经研究.pdf")
    paper = sample()
    initial = available_filename(tmp_path, paper, "pdf")
    (tmp_path / initial).write_bytes(b"existing")
    assert available_filename(tmp_path, paper, "pdf") == initial[:-4] + "-2.pdf"
    assert (tmp_path / initial).read_bytes() == b"existing"


@pytest.mark.parametrize("payload,error", [(b"<html>login</html>", "authentication_or_error_page"), (b"{\"error\":403}", "authentication_or_error_page"), (b"%PDF-1.4", "file_too_small"), (b"%PDF-1.4" + b" " * 1100, "incomplete_pdf"), (b"X" * 1200, "unsupported_file_signature")])
def test_invalid_download(payload, error, tmp_path):
    path = tmp_path / "not-really.pdf"
    path.write_bytes(payload)
    with pytest.raises(InvalidPaper, match=error):
        validate_paper_file(path)


@pytest.mark.parametrize("header", [b"CAJ\x00", b"HN\x00", b"KDH "])
def test_caj_original_signature(header, tmp_path):
    path = tmp_path / "sample.caj"
    path.write_bytes(header + b" " * 1100)
    assert validate_paper_file(path)["file_type"] == "caj"


def test_pdf_validation_hash_and_identity(tmp_path):
    metadata = validate_paper_file(synthetic_pdf(tmp_path / "sample.pdf"))
    assert metadata["file_type"] == "pdf" and len(metadata["sha256"]) == 64
    a = sample(doi="https://doi.org/10.1/ABC").model_dump()
    assert same_paper(a, a | {"paper_id": "other", "doi": "10.1/abc"})
    assert not same_paper(a, a | {"doi": "10.1/conflict"})
    assert same_paper(a | {"doi": None}, a | {"doi": None, "paper_id": "other"})
    assert not same_paper({"doi": "NA"}, {"doi": "NA"})
