import logging
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock, PropertyMock

import pytest
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
from playwright._impl._errors import TargetClosedError

from app.download import run_download
from app.download_browser import DownloadBrowser
from app.download_diagnostics import download_error_message, log_download_failure, target_closed_error
from app.download_store import Library, Manifest
from app.models import Settings
from tests.test_download_selection import sample, saved_task, synthetic_pdf


def lifecycle_context():
    """Model persistent Chrome exiting when its last page closes."""
    context = MagicMock()
    context.pages = []
    context.browser.is_connected.return_value = True
    close_handlers = []
    context.on.side_effect = lambda event, callback: close_handlers.append(callback) if event == "close" else None

    def close_context():
        context.browser.is_connected.return_value = False
        for callback in close_handlers:
            callback(context)
        for tab in context.pages:
            tab.is_closed.return_value = True
        context.pages = []

    context.close.side_effect = close_context

    def new_page():
        if not context.browser.is_connected():
            raise TargetClosedError()
        page = MagicMock()
        page.url = "about:blank"
        page.is_closed.return_value = False

        def close_page():
            page.is_closed.return_value = True
            context.pages.remove(page)
            if not context.pages:
                context.close()

        page.close.side_effect = close_page
        context.pages.append(page)
        return page

    context.new_page.side_effect = new_page
    anchor = context.new_page()
    return context, anchor


def batch_setup(tmp_path, monkeypatch, action):
    import app.download as module
    import app.download_browser as browser_module
    papers = [sample(f"Synthetic paper {i}", detail_url=f"https://kns.cnki.net/kcms2/article/abstract?id={i}") for i in range(5)]
    task = saved_task(tmp_path / "task", papers)
    context, anchor = lifecycle_context()
    guard, access = MagicMock(), MagicMock()
    titles = {paper.detail_url: paper.title for paper in papers}

    def navigate(page, url, *args):
        page.url = url
        title = Mock()
        title.is_visible.return_value = True
        title.inner_text.return_value = titles[url]
        page.locator.return_value.all.return_value = [title]

    monkeypatch.setattr(browser_module, "navigate", navigate)
    monkeypatch.setattr(browser_module, "current_entry", lambda page: ("pdf", Mock()))
    monkeypatch.setattr(module, "DownloadAccess", Mock(return_value=access))
    monkeypatch.setattr(module, "session_observation", Mock())
    seen = []

    def save(browser, page, kind, staging):
        assert context.browser.is_connected()
        assert not page.is_closed()
        browser.stage = "save download to staging"
        seen.append(page)
        action(context, page, staging, len(seen))

    monkeypatch.setattr(DownloadBrowser, "save", save)

    @contextmanager
    def session(*args, **kwargs):
        try:
            yield context, guard
        finally:
            context.close()

    startup = Mock(side_effect=session)
    monkeypatch.setattr(module, "browser_session", startup)
    return task, context, anchor, papers, seen, startup, guard


@pytest.mark.parametrize("failure", [PlaywrightError("synthetic transfer refused"), PlaywrightTimeoutError("synthetic download timeout")])
def test_first_failure_isolated_and_remaining_four_use_new_pages(tmp_path, monkeypatch, failure):
    def action(context, page, staging, number):
        context.close.assert_not_called()
        if number == 1:
            raise failure
        synthetic_pdf(staging)

    task, context, anchor, papers, pages, startup, _ = batch_setup(tmp_path, monkeypatch, action)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == {"failed": 1, "downloaded": 4}
    assert result["status"] == "incomplete"
    assert len(set(pages)) == 5
    assert all(page.close.call_count == 1 for page in pages)
    anchor.close.assert_not_called()
    context.close.assert_called_once()  # At task exit, never per paper.
    startup.assert_called_once()
    assert len(Library(tmp_path / "data").rows) == 4
    log = (task / "download.log").read_text()
    assert type(failure).__name__ in log and str(failure) in log and "Traceback" in log
    assert "save download to staging" in log and "page_is_closed" in log and "browser_connected" in log


@pytest.mark.parametrize("persistent_failure", [False, True])
def test_target_closed_retries_current_paper_once_without_cascade(tmp_path, monkeypatch, persistent_failure):
    def action(context, page, staging, number):
        if number == 1 or persistent_failure and number == 2:
            page.close()
            raise TargetClosedError()
        synthetic_pdf(staging)

    task, context, anchor, papers, pages, startup, _ = batch_setup(tmp_path, monkeypatch, action)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == ({"failed": 1, "downloaded": 4} if persistent_failure else {"downloaded": 5})
    assert len(pages) == len(set(pages)) == 6
    assert [p.url for p in pages[:2]] == [papers[0].detail_url] * 2
    assert Manifest(task).records[papers[0].paper_id]["attempt_count"] == 2
    assert all(Manifest(task).records[p.paper_id]["attempt_count"] == 1 for p in papers[1:])
    anchor.close.assert_not_called()
    context.close.assert_called_once()
    startup.assert_called_once()


def test_actual_context_disconnect_stops_without_attempting_remaining_papers(tmp_path, monkeypatch):
    def action(context, page, staging, number):
        context.close()
        raise TargetClosedError()

    task, context, _, papers, pages, startup, _ = batch_setup(tmp_path, monkeypatch, action)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["status"] == "incomplete" and result["counts"] == {"failed": 1, "pending": 4}
    assert len(pages) == 1
    assert all(Manifest(task).records[p.paper_id]["attempt_count"] == 0 for p in papers[1:])
    startup.assert_called_once()


def test_closed_target_after_valid_transfer_does_not_redownload(tmp_path, monkeypatch):
    def action(context, page, staging, number):
        synthetic_pdf(staging)
        if number == 1:
            page.close()
            raise TargetClosedError()

    task, _, _, _, pages, _, _ = batch_setup(tmp_path, monkeypatch, action)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == {"downloaded": 5} and len(pages) == 5


def test_backup_failure_cannot_reclassify_published_file_as_failed(tmp_path, monkeypatch):
    task, _, _, _, _, _, guard = batch_setup(tmp_path, monkeypatch, lambda c, p, s, n: synthetic_pdf(s))
    guard.session.record.side_effect = TargetClosedError()
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == {"downloaded": 5} and len(Library(tmp_path / "data").rows) == 5


def test_disconnect_after_publication_retains_file_and_reports_incomplete(tmp_path, monkeypatch):
    task, context, _, _, pages, _, guard = batch_setup(tmp_path, monkeypatch, lambda c, p, s, n: synthetic_pdf(s))

    def backup(**kwargs):
        context.close()
        raise TargetClosedError()

    guard.session.record.side_effect = backup
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["status"] == "incomplete"
    assert result["counts"] == {"downloaded": 1, "pending": 4} and len(pages) == 1


def test_cleanup_replaces_missing_anchor_before_closing_last_owned_tab():
    context, anchor = lifecycle_context()
    browser = DownloadBrowser(context, Mock(), Settings(), Mock())
    detail, popup, unrelated = context.new_page(), context.new_page(), context.new_page()
    browser.paper_pages = [detail, popup]
    browser.close_paper()
    anchor.close.assert_not_called()
    unrelated.close.assert_not_called()
    assert detail.is_closed() and popup.is_closed()
    only = context.new_page()
    browser.paper_pages = [only]
    anchor.close()
    unrelated.close()
    browser.close_paper()
    assert only.is_closed() and len(context.pages) == 1 and not context.pages[0].is_closed()
    context.close.assert_not_called()


def test_cleanup_page_error_never_closes_context_or_masks_original_failure():
    context, anchor = lifecycle_context()
    browser = DownloadBrowser(context, Mock(), Settings(), Mock())
    detail, popup = context.new_page(), context.new_page()
    browser.paper_pages = [detail, popup]
    popup.close.side_effect = TargetClosedError()
    browser.close_paper()
    assert detail.is_closed()
    anchor.close.assert_not_called()
    context.close.assert_not_called()


def test_diagnostics_preserve_message_traceback_and_redact_credentials(caplog):
    context, page = lifecycle_context()
    page.url = "https://kns.cnki.net/kcms2/article/abstract?token=synthetic-url-token"
    message = ('synthetic download failure at https://sso.invalid/ticket/hidden-route?ticket=synthetic-ticket\n'
               'password="synthetic secret with spaces" token=synthetic-token\n'
               'Cookie: session=synthetic-cookie; extra=synthetic-extra\n'
               '  - Cookie: session=synthetic-inline; extra=synthetic-extra\n'
               'Authorization: Bearer synthetic-bearer')
    try:
        raise PlaywrightError(message)
    except PlaywrightError as exc:
        log_download_failure(logging.getLogger("synthetic_download_diagnostics"), exc, stage="wait for download event",
                             context=context, page=page, popups=[page], download_events=["popup"])
    log = caplog.text
    assert "Error: synthetic download failure" in log and "Traceback" in log
    assert "popup_count" in log and "download_events" in log and "context_closed" in log
    for secret in ["synthetic-url-token", "hidden-route", "synthetic-ticket", "synthetic secret with spaces",
                   "synthetic-token", "synthetic-cookie", "synthetic-inline", "synthetic-extra", "synthetic-bearer"]:
        assert secret not in log


def test_malformed_url_in_exception_does_not_break_diagnostics():
    result = download_error_message(PlaywrightError("synthetic failure at http://[invalid?token=synthetic-private"))
    assert result.startswith("Error: synthetic failure") and "synthetic-private" not in result


def test_navigation_suppressed_target_closed_cause_remains_diagnosable():
    from app.utils import NavigationError
    try:
        try:
            raise TargetClosedError("synthetic navigation target has been closed")
        except PlaywrightError:
            raise NavigationError("Navigation failed") from None
    except NavigationError as exc:
        assert target_closed_error(exc)
        assert "TargetClosedError: synthetic navigation" in download_error_message(exc)


def popup_setup(monkeypatch):
    import app.download_browser as module
    context, anchor = lifecycle_context()
    detail, popup = context.new_page(), context.new_page()
    detail.url = popup.url = "https://kns.cnki.net/test"
    entry, event, access = Mock(), Mock(), Mock()
    entry.get_attribute.return_value = "_blank"
    monkeypatch.setattr(module, "current_entry", lambda p: ("pdf", entry))
    handlers = {}
    detail.on.side_effect = lambda name, callback: handlers.__setitem__(name, callback)
    popup.on.side_effect = lambda name, callback: handlers.__setitem__(name, callback)
    browser = DownloadBrowser(context, access, Settings(), Mock())
    browser.paper_pages = [detail]
    return context, detail, popup, entry, event, handlers, browser


def test_delayed_popup_download_survives_opener_closure(tmp_path, monkeypatch):
    context, page, popup, entry, event, handlers, browser = popup_setup(monkeypatch)
    info = page.expect_download.return_value.__enter__.return_value
    type(info).value = PropertyMock(side_effect=TargetClosedError())

    def click(**kwargs):
        handlers["popup"](popup)
        page.close()

    entry.click.side_effect = click
    popup.wait_for_timeout.side_effect = lambda ms: handlers["download"](event)
    browser.save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_called_once()
    entry.click.assert_called_once()
    page.expect_popup.assert_called_once()
    context.close.assert_not_called()
    assert browser.download_events == ["popup"]
    browser.close_paper()
    assert popup.is_closed()
    context.close.assert_not_called()


def test_popup_download_received_during_click_target_closure(tmp_path, monkeypatch):
    context, page, popup, entry, event, handlers, browser = popup_setup(monkeypatch)
    page.expect_download.return_value.__enter__.return_value.is_done.return_value = False

    def click(**kwargs):
        handlers["popup"](popup)
        handlers["download"](event)
        page.close()
        raise TargetClosedError()

    entry.click.side_effect = click
    browser.save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_called_once()
    context.close.assert_not_called()


def test_direct_download_received_before_click_target_closure_is_saved(tmp_path, monkeypatch):
    context, page, _, entry, event, _, browser = popup_setup(monkeypatch)
    page.expect_download.return_value.__enter__.return_value.value = event

    def click(**kwargs):
        page.close()
        raise TargetClosedError()

    entry.click.side_effect = click
    browser.save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_called_once()
    context.close.assert_not_called()


def test_closed_context_during_new_page_stops_without_reusing_dead_target():
    context, _ = lifecycle_context()
    browser = DownloadBrowser(context, Mock(), Settings(), Mock())
    context.new_page.side_effect = TargetClosedError()
    with pytest.raises(PlaywrightError):
        browser.open(sample())
    assert not browser.connected()
    context.close.assert_not_called()


def test_closed_popup_without_download_requires_manual_action(tmp_path, monkeypatch):
    from itertools import count
    from types import SimpleNamespace
    import app.download_browser as module
    from app.download_routes import ManualDownloadRequired
    ticks = count(0, 10)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    context, page, popup, entry, event, handlers, browser = popup_setup(monkeypatch)
    page.expect_download.return_value.__enter__.return_value.is_done.return_value = False

    def click(**kwargs):
        handlers["popup"](popup)
        popup.close()

    entry.click.side_effect = click
    with pytest.raises(ManualDownloadRequired) as caught:
        browser.save(page, "pdf", tmp_path / "stage")
    assert not target_closed_error(caught.value)
    event.save_as.assert_not_called()
    context.close.assert_not_called()


def test_direct_download_cancels_unused_popup_wait(tmp_path, monkeypatch):
    context, page, _, entry, event, _, browser = popup_setup(monkeypatch)
    page.expect_download.return_value.__enter__.return_value.value = event
    browser.save(page, "pdf", tmp_path / "stage")
    event.save_as.assert_called_once()
    # A non-null exception on exit cancels Playwright's pending competing wait.
    assert page.expect_popup.return_value.__exit__.call_args.args[-2] is not None
    assert browser.download_events == ["detail page"]
    context.close.assert_not_called()
