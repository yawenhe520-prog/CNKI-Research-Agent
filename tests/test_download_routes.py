import logging
from contextlib import contextmanager
from itertools import count
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from playwright.sync_api import Error as PlaywrightError

from app.download_browser import DownloadBrowser
from app.download_routes import DownloadRoute, ManualDownloadRequired, entry_details, followup_entry
from app.models import Settings
from app.utils import UserStopped
from tests.test_download_lifecycle import lifecycle_context


def route_setup(monkeypatch, href=""):
    import app.download_browser as module
    context, anchor = lifecycle_context()
    callbacks, controls, created = {}, {}, []

    def emit(obj, event, value):
        for callback in list(callbacks.get((obj, event), [])):
            callback(value)

    def wire(obj):
        old_on = obj.on.side_effect

        def on(event, callback):
            if old_on:
                old_on(event, callback)
            callbacks.setdefault((obj, event), []).append(callback)

        obj.on.side_effect = on
        obj.remove_listener.side_effect = lambda event, callback: callbacks[(obj, event)].remove(callback)

    wire(context)
    original_new = context.new_page.side_effect

    def new_page():
        page = original_new()
        wire(page)
        page.frames = []
        page.locator.return_value.all.return_value = []
        page.get_by_role.return_value.all.return_value = []
        page.expect_download.return_value.__enter__.return_value.is_done.return_value = False
        created.append(page)
        emit(context, "page", page)
        return page

    context.new_page.side_effect = new_page
    page = context.new_page()
    page.url = "https://kns.cnki.net/article"
    entry, event, access = Mock(), Mock(), Mock()
    entry.evaluate.return_value = {"tag": "a", "href": href, "target": "_blank", "data": {}, "onclick": None}
    entry.get_attribute.return_value = "_blank"
    monkeypatch.setattr(module, "current_entry", lambda tab: ("pdf", entry))
    monkeypatch.setattr(module, "followup_entry", lambda tab, kind, content_type: controls.get(tab))
    ticks = count(0, 2)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    browser = DownloadBrowser(context, access, Settings(), logging.getLogger("synthetic_routes"))
    browser.paper_pages = [page]
    return SimpleNamespace(context=context, page=page, entry=entry, event=event, access=access,
                           controls=controls, emit=emit, created=created, browser=browser, callbacks=callbacks)


def test_popup_navigation_reaches_pdf_viewer_then_download(tmp_path, monkeypatch, caplog):
    flow = route_setup(monkeypatch)
    download_button = Mock()
    download_button.evaluate.return_value = {"tag": "button", "href": "", "data": {}}
    download_button.get_attribute.return_value = None

    def click(**kwargs):
        popup = flow.context.new_page()
        popup.url = "https://kns.cnki.net/intermediate"

        def navigate(ms):
            popup.url = "https://kns.cnki.net/current.pdf?token=synthetic-private"
            flow.emit(flow.context, "response", SimpleNamespace(
                frame=SimpleNamespace(page=popup), headers={"content-type": "application/pdf"},
                request=SimpleNamespace(is_navigation_request=lambda: True), url=popup.url, status=200))
            flow.controls[popup] = (download_button, "PDF viewer")

        popup.wait_for_timeout.side_effect = navigate
        download_button.click.side_effect = lambda **kw: flow.emit(popup, "download", flow.event)

    flow.entry.click.side_effect = click
    with caplog.at_level(logging.INFO):
        flow.browser.save(flow.page, "pdf", tmp_path / "stage")
    flow.event.save_as.assert_called_once_with(str(tmp_path / "stage"))
    download_button.click.assert_called_once()
    flow.entry.click.assert_called_once()
    assert "application/pdf" in caplog.text and "Following PDF viewer" in caplog.text
    assert "synthetic-private" not in caplog.text
    flow.context.close.assert_not_called()


def test_temporary_popup_closes_but_replacement_tab_downloads(tmp_path, monkeypatch):
    flow = route_setup(monkeypatch)

    def click(**kwargs):
        temporary = flow.context.new_page()
        temporary.url = "https://kns.cnki.net/temporary"
        replacement = flow.context.new_page()
        replacement.url = "https://kns.cnki.net/download"
        temporary.close()
        replacement.wait_for_timeout.side_effect = lambda ms: flow.emit(replacement, "download", flow.event)

    flow.entry.click.side_effect = click
    flow.browser.save(flow.page, "pdf", tmp_path / "stage")
    flow.entry.click.assert_called_once()
    flow.event.save_as.assert_called_once()
    assert len(flow.browser.popups) == 2
    flow.context.close.assert_not_called()
    assert all(not handlers for (obj, name), handlers in flow.callbacks.items() if name != "close")


def test_authenticated_href_fallback_uses_exact_supplied_url_once(tmp_path, monkeypatch):
    href = "https://kns.cnki.net/provided.pdf?token=synthetic-private"
    flow = route_setup(monkeypatch, href)
    new_page = flow.context.new_page.side_effect

    def fallback():
        page = new_page()

        def goto(url, **kwargs):
            assert url == href
            page.url = url
            flow.emit(page, "download", flow.event)
            raise PlaywrightError("net::ERR_ABORTED")

        page.goto.side_effect = goto
        return page

    flow.context.new_page.side_effect = fallback
    flow.browser.save(flow.page, "pdf", tmp_path / "stage")
    assert len(flow.created) == 2
    flow.created[-1].goto.assert_called_once_with(href, wait_until="domcontentloaded", timeout=30000)
    flow.event.save_as.assert_called_once()
    flow.context.close.assert_not_called()


@pytest.mark.parametrize("href", ["", "javascript:download()", "https://kns.cnki.net/current-link"])
def test_exhausted_routes_require_manual_download_and_leave_pages_open(tmp_path, monkeypatch, href):
    flow = route_setup(monkeypatch, href)
    with pytest.raises(ManualDownloadRequired):
        flow.browser.save(flow.page, "pdf", tmp_path / "stage")
    assert len(flow.created) == (2 if href.startswith("https:") else 1)
    if len(flow.created) == 2:
        flow.created[-1].goto.assert_called_once()
    flow.page.close.assert_not_called()
    flow.context.close.assert_not_called()
    flow.event.save_as.assert_not_called()


def test_authentication_pause_is_not_bypassed_by_href(tmp_path, monkeypatch):
    flow = route_setup(monkeypatch, "https://kns.cnki.net/current-link")
    flow.access.check_all.side_effect = [None, UserStopped("Verification pending")]
    with pytest.raises(UserStopped):
        flow.browser.save(flow.page, "pdf", tmp_path / "stage")
    assert len(flow.created) == 1
    flow.event.save_as.assert_not_called()


def test_viewer_control_is_selected_by_accessible_label_only_when_pdf_is_detected():
    page, button = MagicMock(), Mock()
    page.frames = []
    page.locator.return_value.all.return_value = []
    button.is_visible.return_value = button.is_enabled.return_value = True
    button.get_attribute.return_value = None

    def role(kind, *, name, **kwargs):
        locator = Mock()
        locator.all.return_value = [button] if kind == "button" and hasattr(name, "match") and name.match("Download") else []
        return locator

    page.get_by_role.side_effect = role
    assert followup_entry(page, "pdf") is None
    assert followup_entry(page, "pdf", "application/pdf") == (button, "PDF viewer")
    assert followup_entry(page, "caj", "application/pdf") is None
    button.is_visible.return_value = False
    assert followup_entry(page, "pdf", "application/pdf") is None


def test_entry_logging_redacts_all_dynamic_values(caplog):
    entry = Mock()
    href = "https://kns.cnki.net/provided?token=synthetic-href-secret"
    entry.evaluate.return_value = {"tag": "a", "href": href, "target": "_blank",
                                   "onclick": "run('synthetic-onclick-secret')",
                                   "data": {"data-route": "synthetic-data-secret"}}
    with caplog.at_level(logging.INFO):
        assert entry_details(entry, logging.getLogger("synthetic_entry")) == href
    assert "data-route" in caplog.text and "onclick" in caplog.text and "_blank" in caplog.text
    assert all(value not in caplog.text for value in ("synthetic-href-secret", "synthetic-onclick-secret", "synthetic-data-secret"))


def test_scoped_observer_does_not_claim_or_close_preexisting_pages(monkeypatch):
    flow = route_setup(monkeypatch)
    other = flow.context.new_page()
    with DownloadRoute(flow.browser, flow.page) as route:
        route.discover()
        assert other not in route.pages
    flow.browser.close_paper()
    other.close.assert_not_called()
    flow.context.close.assert_not_called()
