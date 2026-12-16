"""Offline regressions; synthetic inputs are not live CNKI acceptance evidence."""
from contextlib import contextmanager
import json
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app import search, selectors as S
from app.models import Settings
from app.parser import extract_row
from app.search_debug import DebugHTML, SearchUI, pause_debug
from app.utils import AgentError, SelectorError
from tests.test_core import query


def node(visible=True):
    result = Mock()
    result.is_visible.return_value = visible
    return result


def matches(*nodes):
    locator = Mock()
    locator.all.return_value = list(nodes)
    locator.nth.side_effect = lambda index: nodes[index]
    return locator


def form_page():
    page, form, row = Mock(), node(), node()
    page.locator.return_value = matches(form)
    form.locator.side_effect = lambda selector: matches(row) if selector == S.SUBJECT_ROWS else matches()
    field = node()
    field.inner_text.return_value = "主题"
    row.locator.side_effect = lambda selector: matches(field) if selector == S.ROW_FIELD else matches()
    form.get_by_role.side_effect = lambda role, **kwargs: matches(node())
    form.get_by_text.return_value = matches()
    form.get_by_label.return_value = matches(node())
    return page, form, row


def test_candidates_prefer_role_and_skip_hidden_matches():
    hidden, first, second, fallback = node(False), node(), node(), node()
    ui = SearchUI(Mock(), Mock(), 1000)
    result = ui.find("Subject input", [("role=textbox", matches(hidden, first, second)), ("CSS fallback", matches(fallback))])
    assert result is first
    assert ui.selected == "role=textbox >> nth=1"
    assert list(ui.attempts.values()) == [[("role=textbox", 3, [False, True, True]), ("CSS fallback", 1, [True])]]


def test_search_uses_only_first_visible_subject_row_and_visible_button(monkeypatch):
    page, form, row = form_page()
    monkeypatch.setattr(search, "select_journal_database", Mock())
    monkeypatch.setattr(search, "set_native_filters", Mock())
    hidden_row, author_row = node(False), node()
    form.locator.side_effect = lambda selector: matches(hidden_row, row, author_row) if selector == S.SUBJECT_ROWS else matches()
    input_box, button = node(), node()
    row.get_by_role.return_value = matches(node(False), input_box)
    form.get_by_role.side_effect = lambda role, **kwargs: matches(node(False), button) if role == "button" else matches(node())
    dates, results = Mock(), Mock()
    monkeypatch.setattr(search, "set_journal_years", dates)
    monkeypatch.setattr(search, "wait_results", results)
    settings = Settings()
    search.execute_search(page, query(), settings, Mock())
    input_box.fill.assert_called_once_with(query().expression)
    author_row.get_by_role.assert_not_called()
    hidden_row.get_by_role.assert_not_called()
    row.get_by_role.assert_called_once_with("textbox")
    page.get_by_placeholder.assert_not_called()
    button.click.assert_called_once_with()
    assert dates.call_count == 1
    assert dates.call_args.args[1].year_start == 2020
    assert dates.call_args.args[1].year_end == 2026


def test_missing_first_row_input_does_not_select_author_row(monkeypatch):
    page, form, row = form_page()
    monkeypatch.setattr(search, "select_journal_database", Mock())
    monkeypatch.setattr(search, "set_native_filters", Mock())
    row.get_by_role.return_value = matches()
    ui = SearchUI(page, Mock(), 1000)
    # Form, reset, row and field are found on their first probe; input expires.
    monkeypatch.setattr("app.search_debug.time.monotonic", Mock(side_effect=[0] * 12 + [2]))
    with pytest.raises(SelectorError, match="First-row subject input"):
        search.execute_search(page, query(), Settings(), ui.guard, ui)
    assert ui.stage == "First-row subject input"
    assert page.locator.call_count == 2
    page.locator.assert_called_with(S.ADVANCED_FORM)
    row.get_by_role.assert_called_once_with("textbox")


def test_html_snapshot_removes_private_payloads_preserving_dom_structure():
    document = DebugHTML("https://kns.cnki.net/kns8s/AdvSearch")
    document.feed('''<script>const token="synthetic-private";</script>
        <meta name="token" content="synthetic-private">
        <input type="password" value="synthetic-private">
        <input type="hidden" value="synthetic-private">
        <textarea>synthetic-private</textarea>
        <a href="/article?ticket=synthetic-private" onclick="synthetic-private">Title</a>
        <input data-tipid="gradetxt-1" value="synthetic-private">
        <input type="button" value="检索"><div data-token="synthetic-private">主题</div>''')
    html = "".join(document.parts)
    assert "synthetic-private" not in html
    assert 'data-tipid="gradetxt-1"' in html and 'value="检索"' in html
    assert "ticket=[redacted]" in html


def debug_page():
    page = Mock()
    page.is_closed.return_value = False
    page.url = "https://kns.cnki.net/kns8s/AdvSearch?ticket=synthetic-private"
    page.title.return_value = "高级检索-中国知网"
    page.content.return_value = '<input data-tipid="gradetxt-1" value="synthetic-private">'
    page.screenshot.return_value = b"synthetic PNG bytes"
    return page


def test_debug_snapshots_and_pause_keep_browser_open_until_q(tmp_path, capsys):
    page = debug_page()
    ui = SearchUI(page, Mock(), 1000)
    ui.track("First-row subject input", [("role=textbox", matches(node(False), node()))])
    ui.probe()
    read_input = Mock(side_effect=["", "SAVE", "q"])
    pause_debug(ui, Mock(), PlaywrightTimeout("synthetic-private"), directory=tmp_path, read_input=read_input)
    assert read_input.call_count == 3
    page.close.assert_not_called()
    page.screenshot.assert_called_once()
    assert page.screenshot.call_args.kwargs["mask"]
    for filename in ("current_url.txt", "page.html", "timeout.png"):
        assert (tmp_path / filename).is_file()
        assert (tmp_path / filename).stat().st_mode & 0o777 == 0o600
    assert "synthetic-private" not in (tmp_path / "page.html").read_text() + (tmp_path / "current_url.txt").read_text()
    output = capsys.readouterr().out
    assert "DEBUG PAUSED \u2014 inspect CNKI page" in output
    assert "count=2; visible=[False, True]" in output
    assert "Current page title: 高级检索-中国知网" in output
    assert "selector=role=textbox >> nth=1" in output
    assert "synthetic-private" not in output


def install_search_session(monkeypatch, task):
    page, guard, context = debug_page(), Mock(), Mock()
    context.new_page.return_value = page
    events = []

    @contextmanager
    def session(*args):
        events.append("open")
        try:
            yield context, guard
        finally:
            events.append("close")

    monkeypatch.setattr(search, "browser_session", session)
    monkeypatch.setattr(search, "create_task", lambda _: task)
    monkeypatch.setattr(search, "setup_logging", lambda _: Mock())
    monkeypatch.setattr(search, "navigate", Mock())
    monkeypatch.setattr(search, "search_entry", lambda _: "https://kns.cnki.net/kns8s/AdvSearch")
    monkeypatch.setattr(search, "confirm_native_filters", Mock())
    monkeypatch.setattr(search, "verify_native_filters", Mock())
    page.locator.return_value.inner_text.return_value = "共找到 20 条结果"
    return page, events


@pytest.mark.parametrize("error", [PlaywrightTimeout("synthetic-private"), SelectorError("First-row subject input unavailable")])
def test_failure_pauses_before_teardown_and_never_exports_empty_success(monkeypatch, tmp_path, error):
    page, events = install_search_session(monkeypatch, tmp_path)

    def fail(page, query, settings, guard, ui):
        ui.track("First-row subject input", [("role=textbox", matches())])
        raise error

    def pause(ui, logger, exc):
        assert ui.page is page and events == ["open"]
        status = json.loads((tmp_path / "status.json").read_text())
        assert (status["status"], status["records"], status["date_filter_status"]) == ("failed", 0, "not_attempted")
        events.append("pause")

    monkeypatch.setattr(search, "execute_search", fail)
    monkeypatch.setattr(search, "pause_debug", pause)
    with pytest.raises(SelectorError, match="First-row subject input"):
        search.run_search(query(dry_run=True), Settings())
    assert events == ["open", "pause", "close"]
    assert not (tmp_path / "literature.csv").exists()
    assert not (tmp_path / "literature.xlsx").exists()


def test_zero_results_are_explicit_non_success(monkeypatch, tmp_path):
    install_search_session(monkeypatch, tmp_path)
    monkeypatch.setattr(search, "execute_search", lambda *args: None)
    monkeypatch.setattr(search, "apply_academic_filter", lambda *args: None)
    search.run_search(query(dry_run=True), Settings())
    status = json.loads((tmp_path / "status.json").read_text())
    assert (status["status"], status["records"], status["stop_reason"]) == ("no_qualified_results", 0, "results_exhausted")
    assert not (tmp_path / "literature.csv").exists()


def test_observed_result_columns_keep_blank_header_and_do_not_use_download_count():
    row, cells, link = Mock(), Mock(), Mock()
    headers = ["", "题名", "作者", "来源", "发表时间", "数据库", "被引", "下载", "操作"]
    cells.all_inner_texts.return_value = ["1", "Synthetic title", "Author A;Author B", "Synthetic source", "2024-08-15", "期刊", "", "10", "下载"]
    cells.nth.return_value.locator.return_value.all_inner_texts.return_value = ["Author A", "Author B"]
    row.locator.return_value = cells
    link.get_attribute.return_value = "https://kns.cnki.net/kcms2/article/abstract?filename=synthetic-record"
    link.inner_text.return_value = "Synthetic title"
    paper = extract_row(row, headers, query(), "https://kns.cnki.net/kns8s/AdvSearch", link)
    assert (paper.title, paper.authors, paper.first_author, paper.journal, paper.year) == ("Synthetic title", "Author A; Author B", "Author A", "Synthetic source", 2024)
    assert paper.citation_count is None
    cells.nth.assert_called_once_with(2)
