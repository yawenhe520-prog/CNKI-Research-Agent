import json
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

import pytest
from openpyxl import load_workbook
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from app.bibliography import export_bibtex
from app.download import export_task, promote_file, reuse_file, run_download
from app.download_browser import DownloadAccess, DownloadBrowser, current_entry
from app.download_routes import ManualDownloadRequired
from app.download_store import Library, Manifest, STATUSES, valid_stored_file
from app.models import Settings
from app.paper_files import validate_paper_file
from app.selection import ensure_selection, selection_values
from app.status import status_report
from app.utils import AgentError, UserStopped
from tests.test_download_selection import sample, saved_task, synthetic_pdf


def test_manifest_durable_statuses(tmp_path):
    paper = sample()
    manifest = Manifest(tmp_path)
    for status in STATUSES:
        manifest.update(paper, download_status=status, attempt_count=2, last_attempt="synthetic time")
        loaded = Manifest(tmp_path).records[paper.paper_id]
        assert loaded["download_status"] == status and loaded["attempt_count"] == 2
    assert (manifest.path.stat().st_mode & 0o777) == 0o600
    with pytest.raises(AgentError):
        manifest.update(paper, download_status="fake_success")


def test_global_dedup_one_file_multiple_topics_and_integrity(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    p = sample(doi="10.1000/synthetic")
    q = p.model_copy(update={"paper_id": "another-task-id", "search_topic": "企业创新"})
    saved_task(first, [p]); saved_task(second, [q])
    library = Library(tmp_path / "data")
    record = promote_file(p, first, synthetic_pdf(tmp_path / "staging"), Manifest(first), library)
    result = reuse_file(q, second, Manifest(second), library)
    assert result["download_status"] == "already_exists"
    assert len(library.rows) == 1
    assert library.rows[0]["research_topics"] == "数字经济;企业创新"
    assert library.rows[0]["search_ids"] == "first;second"
    assert len(list((library.root / "papers").glob("*.pdf"))) == 1
    assert (second / "papers" / result["filename"]).resolve() == (first / "papers" / record["filename"]).resolve()
    library.export()
    book = load_workbook(library.root / "library.xlsx")
    headers = [c.value for c in book.active[1]]
    row = dict(zip(headers, next(book.active.iter_rows(min_row=2, values_only=True))))
    assert row["filename"] == record["filename"] and row["file_size"] > 1024
    book.close()
    from pathlib import Path
    Path(record["local_file_path"]).write_bytes(b"<html>expired</html>")
    assert not valid_stored_file(result) and library.find(q) is None


def test_crash_after_file_publication_recovers_without_redownload(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample()])
    paper, library, manifest = sample(), Library(tmp_path / "data"), Manifest(task)
    original = manifest.update
    def crash(paper, **values):
        if values.get("download_status") == "downloaded":
            raise KeyboardInterrupt
        return original(paper, **values)
    monkeypatch.setattr(manifest, "update", crash)
    with pytest.raises(KeyboardInterrupt):
        promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), manifest, library)
    assert Manifest(task).records[paper.paper_id]["download_status"] == "downloading"
    result = reuse_file(paper, task, Manifest(task), Library(library.root))
    assert result["download_status"] == "already_exists" and valid_stored_file(result)


def test_unrelated_filename_collision_does_not_overwrite(tmp_path):
    a = sample(doi="10.1000/one")
    b = sample(doi="10.1000/two", paper_id="other")
    first, second = saved_task(tmp_path / "first", [a]), saved_task(tmp_path / "second", [b])
    library = Library(tmp_path / "data")
    one = promote_file(a, first, synthetic_pdf(tmp_path / "s1"), Manifest(first), library)
    assert library.find(b) is None
    two = promote_file(b, second, synthetic_pdf(tmp_path / "s2"), Manifest(second), library)
    assert two["filename"] == one["filename"][:-4] + "-2.pdf"
    assert valid_stored_file(one) and valid_stored_file(two)


def test_bibtex_real_fields_selection_and_stable_chinese_id(tmp_path):
    paper = sample(doi="10.1000/test", volume="2", issue="3", pages="1-9", abstract=None)
    task = saved_task(tmp_path / "task", [paper])
    manifest, library = Manifest(task), Library(tmp_path / "data")
    promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), manifest, library)
    path = export_bibtex(task, [paper], manifest.records)
    text = path.read_text()
    assert "@article{cnki" + paper.paper_id in text
    assert "张三 and 李四" in text and "number = {3}" in text and "doi = {10.1000/test}" in text
    assert "abstract =" not in text and "NA" not in text
    export_bibtex(task, [], manifest.records)
    assert path.read_text() == ""


def test_bibtex_collision_and_escaping(tmp_path):
    a = sample("Digital Economy & Innovation", first_author="Wang", paper_id="first", doi="10.1/a")
    b = sample("Digital Economy & Innovation", first_author="Wang", paper_id="second", doi="10.1/b")
    task = saved_task(tmp_path / "task", [a, b])
    manifest, library = Manifest(task), Library(tmp_path / "data")
    for paper in (a, b):
        promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), manifest, library)
    text = export_bibtex(task, [a, b], manifest.records).read_text()
    assert "Wang2025DigitalEconomyInnovationa" in text and "Wang2025DigitalEconomyInnovationb" in text
    assert r"Economy \& Innovation" in text


def fake_browser(monkeypatch, error=None):
    import app.download as module
    context, guard, page = MagicMock(), MagicMock(), MagicMock()
    context.pages = []
    page.url = "https://kns.cnki.net/kcms2/article/abstract"
    page.is_closed.return_value = False
    browser = MagicMock()
    def open_paper(paper):
        context.pages = [page]
        return page, "pdf"
    browser.open.side_effect = open_paper
    def save(page, kind, path):
        if error:
            raise error
        synthetic_pdf(path)
    browser.save.side_effect = save
    @contextmanager
    def session(*args, **kwargs):
        yield context, guard
    session_mock = Mock(side_effect=session)
    monkeypatch.setattr(module, "browser_session", session_mock)
    monkeypatch.setattr(module, "DownloadBrowser", Mock(return_value=browser))
    monkeypatch.setattr(module, "session_observation", Mock())
    return browser, session_mock


def test_dry_run_never_clicks_or_marks_downloaded(tmp_path, monkeypatch):
    paper = sample()
    task = saved_task(tmp_path / "task", [paper])
    browser, session = fake_browser(monkeypatch)
    result = run_download(task, Settings(), dry_run=True, read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["status"] == "completed"
    browser.save.assert_not_called()
    assert session.call_args.kwargs["accept_downloads"] is False
    assert not (task / "download_manifest.json").exists() and not (tmp_path / "data/library.json").exists()
    report = json.loads((task / "download_dry_run.json").read_text())
    assert report["papers"][0]["entry_type"] == "pdf"


def test_confirmation_cancel_starts_no_browser(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample()])
    _, session = fake_browser(monkeypatch)
    result = run_download(task, Settings(), read_input=lambda _: "n", data_root=tmp_path / "data")
    assert result["status"] == "cancelled"
    session.assert_not_called()


def test_download_selected_only_and_second_run_reuses_file(tmp_path, monkeypatch):
    a, b = sample(), sample("Not selected")
    task = saved_task(tmp_path / "task", [a, b])
    path = ensure_selection(task)
    book = load_workbook(path)
    book.active["A3"] = False
    book.save(path); book.close()
    browser, session = fake_browser(monkeypatch)
    data = tmp_path / "data"
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert result["counts"]["downloaded"] == 1 and browser.save.call_count == 1
    assert browser.open.call_args.args[0].paper_id == a.paper_id
    assert not selection_values(path)[b.paper_id]
    assert Manifest(task).records[b.paper_id]["download_status"] == "skipped"
    session.reset_mock(); browser.reset_mock()
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    session.assert_not_called()
    assert result["counts"]["already_exists"] == 1
    assert len(Library(data).rows) == 1


def test_ordinary_failure_continues_and_logs_no_url_tokens(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample(), sample("Second paper")])
    browser, _ = fake_browser(monkeypatch, PlaywrightError("https://secret.invalid/?token=should_not_appear"))
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert browser.save.call_count == 2 and result["counts"]["failed"] == 2
    assert "should_not_appear" not in (task / "download.log").read_text()
    assert not list((tmp_path / "data/papers").glob("*.pdf"))


def test_interruption_retains_progress(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample(), sample("second")])
    browser, _ = fake_browser(monkeypatch)
    calls = 0
    def save(page, kind, path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        synthetic_pdf(path)
    browser.save.side_effect = save
    with pytest.raises(KeyboardInterrupt):
        run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    statuses = [row["download_status"] for row in Manifest(task).records.values()]
    assert statuses == ["downloaded", "pending"]
    assert json.loads((task / "download_status.json").read_text())["status"] == "incomplete"


def test_guard_delegates_authentication_and_requests_current_paper_retry():
    from app.session import AuthenticationRecovered
    context, guard, logger, page = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    guard.reason.side_effect = ["CNKI/university authentication page. Run: python agent.py login", None]
    page.url = "https://kns.cnki.net/login?token=secret"
    page.is_closed.return_value = False
    page.get_by_text.return_value.all.return_value = []
    pause, read = Mock(), Mock(return_value="")
    access = DownloadAccess(context, guard, logger, pause, read)
    with pytest.raises(AuthenticationRecovered):
        access.check(page)
    pause.assert_called_once()
    guard.recover_authentication.assert_called_once_with(page, read_input=read)


def test_guard_stop_leaves_manual_state_to_caller():
    pause = Mock()
    access = DownloadAccess(MagicMock(), MagicMock(), Mock(), pause, lambda _: "q")
    page = MagicMock(url="https://kns.cnki.net/verify")
    with pytest.raises(UserStopped):
        access.pause(page, "HTTP 429")
    pause.assert_called_once_with("HTTP 429")


def test_entry_prefers_pdf_and_does_not_fall_through_disabled_pdf():
    page, pdf, caj = MagicMock(), MagicMock(), MagicMock()
    pdf.is_visible.return_value = caj.is_visible.return_value = True
    pdf.is_enabled.return_value = caj.is_enabled.return_value = True
    pdf.get_attribute.return_value = caj.get_attribute.return_value = None
    page.get_by_role.side_effect = lambda role, name, exact: Mock(all=lambda: [pdf if name == "PDF下载" else caj])
    assert current_entry(page) == ("pdf", pdf)
    pdf.is_enabled.return_value = False
    with pytest.raises(AgentError, match="disabled"):
        current_entry(page)


def test_export_preserves_false_and_does_not_change_search_exports(tmp_path):
    task = saved_task(tmp_path / "task", [sample()])
    path = ensure_selection(task)
    book = load_workbook(path); book.active["A2"] = False; book.save(path); book.close()
    literature = task / "literature.csv"
    literature.write_text("existing search results")
    export_task(task, tmp_path / "data")
    assert not next(iter(selection_values(path).values()))
    assert literature.read_text() == "existing search results"


def test_session_state_file_alone_is_unknown(tmp_path):
    state = tmp_path / "browser_state.json"
    state.write_text("{}")
    report = status_report(tmp_path / "searches", tmp_path, state)
    assert report["CNKI session"] == "unknown" and report["Downloaded"] == 0


def test_download_cli_flags():
    from agent import build_parser
    parser = build_parser()
    args = parser.parse_args(["download", "--dry-run", "--search-id", "saved-task"])
    assert args.dry_run and args.search_id == "saved-task"
    assert parser.parse_args(["export", "--task", "/tmp/task"]).task == "/tmp/task"
    assert parser.parse_args(["status"]).command == "status"


def test_selection_changed_during_detail_visit_prevents_click(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample()])
    path = ensure_selection(task)
    browser, _ = fake_browser(monkeypatch)
    original_open = browser.open.side_effect
    def change_selection(paper):
        book = load_workbook(path)
        book.active["A2"] = False
        book.save(path); book.close()
        return original_open(paper)
    browser.open.side_effect = change_selection
    run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    browser.save.assert_not_called()
    row = Manifest(task).records[sample().paper_id]
    assert row["selected"] is False and row["download_status"] == "skipped"


def test_startup_failure_stops_after_one_attempt(tmp_path, monkeypatch):
    import app.download as module
    task = saved_task(tmp_path / "task", [sample(), sample("second")])
    startup = Mock(side_effect=AgentError("Browser unavailable"))
    monkeypatch.setattr(module, "browser_session", startup)
    with pytest.raises(AgentError, match="Browser unavailable"):
        run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert startup.call_count == 1
    assert json.loads((task / "download_status.json").read_text())["status"] == "incomplete"


def test_html_payload_stays_failed_and_pauses(tmp_path, monkeypatch):
    import app.download as module
    from app.paper_files import InvalidPaper
    task = saved_task(tmp_path / "task", [sample()])
    fake_browser(monkeypatch, InvalidPaper("authentication_or_error_page"))
    read = Mock(side_effect=["", "q"])
    with pytest.raises(UserStopped):
        run_download(task, Settings(), read_input=read, data_root=tmp_path / "data")
    row = Manifest(task).records[sample().paper_id]
    assert row["download_status"] == "failed" and row["download_error"] == "authentication_or_error_page"


def test_browser_captures_popup_download_with_one_click(tmp_path, monkeypatch):
    import app.download_browser as module
    from playwright._impl._impl_to_api_mapping import ImplToApiMapping
    context, page, popup, access, entry, event = (MagicMock() for _ in range(6))
    context.pages = [page]
    page.url = popup.url = "https://kns.cnki.net/test"
    page.is_closed.return_value = popup.is_closed.return_value = False
    entry.get_attribute.return_value = "_blank"
    monkeypatch.setattr(module, "current_entry", lambda page: ("pdf", entry))
    # Exercise the installed Python 3.13/Playwright adapter, not just a mock:
    # wrap_handler raises AttributeError for list.append on Playwright 1.63.
    mapping = ImplToApiMapping()
    handlers = {}
    def register(name, callback):
        handlers[name] = mapping.wrap_handler(callback)
    page.on.side_effect = popup.on.side_effect = context.on.side_effect = register
    page.remove_listener.side_effect = popup.remove_listener.side_effect = register
    def click(**kwargs):
        handlers["popup"](popup)
        handlers["download"](event)
    entry.click.side_effect = click
    browser = DownloadBrowser(context, access, Settings(), Mock())
    browser.save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_called_once_with(str(tmp_path / "stage"))
    entry.click.assert_called_once()
    assert [call.args[0] for call in context.on.call_args_list] == ["close", "page", "response"]
    page.expect_popup.assert_called_once_with(timeout=30000)
    assert {call.args[0] for call in context.remove_listener.call_args_list} == {"page", "response"}
    assert page.remove_listener.call_count == popup.remove_listener.call_count == 2


def test_download_click_failure_never_tries_caj(tmp_path, monkeypatch):
    import app.download_browser as module
    context, page, access, entry = (MagicMock() for _ in range(4))
    context.pages = [page]
    page.url = "https://kns.cnki.net/test"
    lookup = Mock(return_value=("pdf", entry))
    monkeypatch.setattr(module, "current_entry", lookup)
    page.expect_download.return_value.__enter__.return_value.is_done.return_value = False
    entry.click.side_effect = PlaywrightError("denied secret=private")
    with pytest.raises(PlaywrightError, match="denied"):
        DownloadBrowser(context, access, Settings(), Mock()).save(page, "pdf", tmp_path / "stage")
    assert lookup.call_count == entry.click.call_count == 1
    assert access.check_all.call_count == 2


def test_download_uses_expect_before_click_then_saves_staging(tmp_path, monkeypatch):
    import app.download_browser as module
    from playwright._impl._impl_to_api_mapping import ImplToApiMapping
    from types import SimpleNamespace
    context, page, access, entry, event = (MagicMock() for _ in range(5))
    context.pages = [page]
    steps = []
    page.url = "https://kns.cnki.net/test"
    mapping = ImplToApiMapping()
    page.on.side_effect = lambda name, callback: mapping.wrap_handler(callback)
    page.remove_listener.side_effect = lambda name, callback: mapping.wrap_handler(callback)
    @contextmanager
    def expect_download(**kwargs):
        assert kwargs["timeout"] == 30000
        steps.append("expect")
        try:
            yield SimpleNamespace(value=event, is_done=lambda: True)
        finally:
            steps.append("wait cleaned")
    page.expect_download.side_effect = expect_download
    entry.click.side_effect = lambda **kwargs: steps.append("click")
    event.save_as.side_effect = lambda path: steps.append("save")
    monkeypatch.setattr(module, "current_entry", lambda page: ("pdf", entry))
    DownloadBrowser(context, access, Settings(), Mock()).save(page, "pdf", tmp_path / "stage.part")
    assert steps == ["expect", "click", "wait cleaned", "save"]
    event.save_as.assert_called_once_with(str(tmp_path / "stage.part"))
    assert [call.args[0] for call in context.on.call_args_list] == ["close", "page", "response"]


def test_download_timeout_does_not_save_and_cleans_callbacks(tmp_path, monkeypatch):
    import app.download_browser as module
    from unittest.mock import PropertyMock
    from app.download_diagnostics import download_error_message
    context, page, access, entry = (MagicMock() for _ in range(4))
    context.pages = [page]
    page.url = "https://kns.cnki.net/test"
    monkeypatch.setattr(module, "current_entry", lambda page: ("pdf", entry))
    expectation = page.expect_download.return_value
    type(expectation.__enter__.return_value).value = PropertyMock(side_effect=PlaywrightTimeoutError("https://example.invalid/?token=private"))
    with pytest.raises(ManualDownloadRequired) as caught:
        DownloadBrowser(context, access, Settings(), Mock()).save(page, "pdf", tmp_path / "stage")
    assert "private" not in download_error_message(caught.value)
    entry.click.assert_called_once()
    assert page.remove_listener.call_count == 2
    assert not (tmp_path / "stage").exists()


def test_expect_wait_still_checks_access_and_respects_manual_stop(tmp_path, monkeypatch):
    import app.download_browser as module
    from types import SimpleNamespace
    context, page, access, entry, event = (MagicMock() for _ in range(5))
    context.pages = [page]
    page.url = "https://kns.cnki.net/test"
    monkeypatch.setattr(module, "current_entry", lambda page: ("pdf", entry))
    @contextmanager
    def expect_download(**kwargs):
        yield SimpleNamespace(value=event, is_done=lambda: False)
    page.expect_download.side_effect = expect_download
    access.check_all.side_effect = [None, UserStopped("Manual verification pending")]
    with pytest.raises(UserStopped):
        DownloadBrowser(context, access, Settings(), Mock()).save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_not_called()
    assert page.remove_listener.call_count == 2


def test_save_failure_cannot_publish_or_claim_downloaded(tmp_path, monkeypatch):
    task = saved_task(tmp_path / "task", [sample()])
    browser, _ = fake_browser(monkeypatch, PlaywrightError("synthetic save_as failure"))
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["status"] == "incomplete" and result["counts"] == {"failed": 1}
    assert Manifest(task).records[sample().paper_id]["download_status"] == "failed"
    assert not Library(tmp_path / "data").rows
    assert (task / "references.bib").read_text() == ""


def test_formula_text_in_library_is_literal(tmp_path):
    paper = sample("=HYPERLINK(\"https://example.invalid\")")
    task = saved_task(tmp_path / "task", [paper])
    library = Library(tmp_path / "data")
    promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), Manifest(task), library)
    library.export()
    book = load_workbook(library.root / "library.xlsx", data_only=False)
    title = book.active.cell(2, list(type(paper).model_fields).index("title") + 1)
    assert title.data_type == "s" and title.value.startswith("=HYPERLINK")
    book.close()


def test_changed_doi_does_not_reuse_conflicting_manifest_file(tmp_path):
    paper = sample(doi="10.1000/original")
    task = saved_task(tmp_path / "task", [paper])
    manifest, library = Manifest(task), Library(tmp_path / "data")
    promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), manifest, library)
    changed = paper.model_copy(update={"doi": "10.1000/different"})
    assert reuse_file(changed, task, manifest, library) is None


def test_validated_stage_can_resume_before_publication(tmp_path, monkeypatch):
    import app.download as module
    paper = sample()
    task = saved_task(tmp_path / "task", [paper])
    data = tmp_path / "data"
    stage = synthetic_pdf(tmp_path / "stage")
    Manifest(task).update(paper, selected=True, download_status="downloading", staging_path=str(stage),
                          local_file_path=str(data / "papers/not-yet-published.pdf"), **validate_paper_file(stage))
    startup = Mock(side_effect=AssertionError("Resume must not open browser"))
    monkeypatch.setattr(module, "browser_session", startup)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert result["counts"]["downloaded"] == 1 and not stage.exists()
    startup.assert_not_called()


def test_export_deselects_no_longer_qualified_manifest_entries(tmp_path):
    paper = sample()
    task = saved_task(tmp_path / "task", [paper])
    data = tmp_path / "data"
    promote_file(paper, task, synthetic_pdf(tmp_path / "stage"), Manifest(task), Library(data))
    ensure_selection(task)
    saved_task(task, [paper.model_copy(update={"filter_status": "rejected"})])
    export_task(task, data)
    assert Manifest(task).records[paper.paper_id]["selected"] is False
    assert (task / "references.bib").read_text() == ""


def test_session_evidence_expires_and_tracks_state_refresh(tmp_path):
    from datetime import datetime, timedelta, timezone
    state = tmp_path / "browser_state.json"
    state.write_text("{}")
    evidence = tmp_path / "session_status.json"
    data = {"browser_engine": "chromium", "status": "valid", "checked_at": datetime.now(timezone.utc).isoformat(), "state_mtime_ns": state.stat().st_mtime_ns}
    evidence.write_text(json.dumps(data))
    assert status_report(tmp_path / "searches", tmp_path, state)["CNKI session"] == "valid"
    data["checked_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    evidence.write_text(json.dumps(data))
    assert status_report(tmp_path / "searches", tmp_path, state)["CNKI session"] == "unknown"
    data["status"] = "expired"
    evidence.write_text(json.dumps(data))
    assert status_report(tmp_path / "searches", tmp_path, state)["CNKI session"] == "expired"
    data["state_mtime_ns"] -= 1
    evidence.write_text(json.dumps(data))
    assert status_report(tmp_path / "searches", tmp_path, state)["CNKI session"] == "unknown"
