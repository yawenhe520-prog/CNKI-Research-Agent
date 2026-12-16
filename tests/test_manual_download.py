import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

from agent import build_parser
from app.download import promote_file, run_download
from app.download_routes import ManualDownloadRequired
from app.download_store import Library, Manifest, valid_stored_file
from app.manual_download import recent_files, receive_manual_file, validate_manual_identity
from app.models import Settings
from app.paper_files import InvalidPaper
from app.utils import AgentError, UserStopped
from tests.test_download import fake_browser
from tests.test_download_routes import route_setup
from tests.test_download_selection import sample, saved_task, synthetic_pdf


def pdf(path, label):
    path.write_bytes(b"%PDF-1.4\n" + label.encode() + b" " * 1100 + b"\n%%EOF\n")
    return path


def test_recent_files_excludes_old_files_and_partial_downloads(tmp_path):
    old = synthetic_pdf(tmp_path / "old.pdf")
    os.utime(old, ns=(1, 1))
    fresh = synthetic_pdf(tmp_path / "fresh.pdf")
    synthetic_pdf(tmp_path / "partial.pdf.crdownload")
    synthetic_pdf(tmp_path / "stage.part")
    assert recent_files([tmp_path], 2) == [fresh]


def test_manual_file_detection_requires_identity_confirmation_and_preserves_source(tmp_path):
    source = synthetic_pdf(tmp_path / "download.pdf")
    destination = tmp_path / "stage.part"
    answers = iter(["", "y"])
    receive_manual_file(sample(), destination, 0, lambda _: next(answers), downloads_dir=tmp_path)
    assert destination.read_bytes() == source.read_bytes() and source.is_file()


@pytest.mark.parametrize("bad", [b"<html>access error</html>", b"%PDF-1.4\n" + b" " * 1100, b"not a paper"])
def test_manual_import_rejects_invalid_file_without_fake_success(tmp_path, bad, capsys):
    source = tmp_path / "bad.pdf"
    source.write_bytes(bad)
    destination = tmp_path / "stage.part"
    answers = iter([str(source), "q"])
    with pytest.raises(UserStopped):
        receive_manual_file(sample(), destination, 0, lambda _: next(answers), downloads_dir=tmp_path)
    assert not destination.exists()
    assert "Manual import not accepted" in capsys.readouterr().out


def test_ambiguous_manual_files_require_user_selection(tmp_path):
    first, second = pdf(tmp_path / "one.pdf", "one"), pdf(tmp_path / "two.pdf", "two")
    candidates = recent_files([tmp_path], 0)
    target = candidates[1]
    answers = iter(["", "2", "y"])
    destination = tmp_path / "stage.part"
    receive_manual_file(sample(), destination, 0, lambda _: next(answers), downloads_dir=tmp_path)
    assert destination.read_bytes() == target.read_bytes()


def test_same_file_cannot_be_imported_as_a_different_paper(tmp_path):
    original, different = sample("Original"), sample("Different")
    library, task = Library(tmp_path / "data"), saved_task(tmp_path / "task", [original])
    promote_file(original, task, synthetic_pdf(tmp_path / "original"), Manifest(task), library)
    with pytest.raises(InvalidPaper, match="file_already_belongs_to_another_paper"):
        validate_manual_identity(different, synthetic_pdf(tmp_path / "duplicate"), library)


def test_manual_pause_keeps_browser_open_until_user_stops_and_persists_status(tmp_path, monkeypatch):
    paper = sample()
    task = saved_task(tmp_path / "task", [paper])
    downloader, _ = fake_browser(monkeypatch, ManualDownloadRequired("synthetic special route"))

    def manual(*args):
        row = Manifest(task).records[paper.paper_id]
        assert row["download_status"] == "manual_download_required"
        assert row["manual_download_since_ns"] > 0
        downloader.close_paper.assert_not_called()
        raise UserStopped("manual download pending")

    downloader.manual_save.side_effect = manual
    with pytest.raises(UserStopped):
        run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert Manifest(task).records[paper.paper_id]["download_status"] == "manual_download_required"
    report = json.loads((task / "download_status.json").read_text())
    assert report["counts"] == {"manual_download_required": 1} and report["status"] == "incomplete"
    assert not Library(tmp_path / "data").rows


def test_in_browser_manual_download_is_detected_and_confirmed(tmp_path, monkeypatch):
    flow = route_setup(monkeypatch)
    flow.event.suggested_filename = "synthetic.pdf"
    flow.event.save_as.side_effect = lambda path: synthetic_pdf(Path(path))
    answers = iter(["", "y"])

    def read(prompt):
        if prompt.startswith("Download manually"):
            flow.emit(flow.page, "download", flow.event)
        return next(answers)

    destination = tmp_path / "stage.part"
    flow.browser.manual_save(sample(), destination, 0, read)
    assert destination.is_file()
    flow.context.close.assert_not_called()
    flow.page.close.assert_not_called()


def test_successful_manual_import_in_current_run_uses_normal_publication(tmp_path, monkeypatch):
    paper, data = sample(), tmp_path / "data"
    task = saved_task(tmp_path / "task", [paper])
    downloader, _ = fake_browser(monkeypatch, ManualDownloadRequired("special entry"))
    downloader.manual_save.side_effect = lambda p, destination, *args: synthetic_pdf(destination)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert result["counts"] == {"downloaded": 1}
    assert valid_stored_file(Manifest(task).records[paper.paper_id])
    assert len(Library(data).rows) == 1


@pytest.mark.parametrize("resume", [False, True])
def test_manual_updates_library_manifest_bibtex_and_preserves_four_successes(tmp_path, monkeypatch, resume):
    import app.download as module
    papers = [sample(f"Synthetic paper {i}") for i in range(5)]
    task, data = saved_task(tmp_path / "task", papers), tmp_path / "data"
    manifest, library = Manifest(task), Library(data)
    completed = [papers[i] for i in (0, 1, 2, 4)]
    for paper in completed:
        promote_file(paper, task, pdf(tmp_path / "stage", paper.paper_id), manifest, library)
        manifest.update(paper, download_status="already_exists")
    before = {paper.paper_id: dict(manifest.records[paper.paper_id]) for paper in completed}
    manual = papers[3]
    manifest.update(manual, selected=True, download_status="manual_download_required", manual_download_since_ns=0)
    source = pdf(tmp_path / "manual.pdf", "special fourth paper")
    answers = iter(["", str(source), "y"])
    if resume:
        startup = Mock(side_effect=AssertionError("Manual resume must not launch a browser"))
        monkeypatch.setattr(module, "browser_session", startup)
    else:
        downloader, startup = fake_browser(monkeypatch, ManualDownloadRequired("special fourth entry"))
        downloader.manual_save.side_effect = lambda p, stage, since, read: receive_manual_file(p, stage, since, read)
    result = run_download(task, Settings(), resume_manual=resume, read_input=lambda _: next(answers), data_root=data)
    assert result["status"] == "completed"
    assert result["counts"] == {"already_exists": 4, "downloaded": 1}
    rows = Manifest(task).records
    assert all(rows[key] == record for key, record in before.items())
    assert valid_stored_file(rows[manual.paper_id]) and source.exists()
    assert rows[manual.paper_id]["filename"].endswith("-Synthetic paper 3-财经研究.pdf")
    assert len(Library(data).rows) == 5
    book = load_workbook(data / "library.xlsx")
    assert book.active.max_row == 6
    book.close()
    assert (task / "references.bib").read_text().count("@article{") == 5
    if resume:
        startup.assert_not_called()
    else:
        startup.assert_called_once()
        downloader.open.assert_called_once()
        assert downloader.open.call_args.args[0].paper_id == manual.paper_id


def test_resume_manual_flag_and_incompatible_dry_run(tmp_path):
    args = build_parser().parse_args(["download", "--resume-manual", "--search-id", "synthetic"])
    assert args.resume_manual
    with pytest.raises(AgentError, match="cannot be combined"):
        run_download(tmp_path, Settings(), resume_manual=True, dry_run=True)
