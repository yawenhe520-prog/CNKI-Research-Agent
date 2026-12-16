"""Offline fixtures match source-tab/table structure observed on live CNKI."""
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app import selectors as S, source_filter as source
from app.models import Settings
from app.search_debug import SearchUI
from app.utils import SelectorError
from tests.test_search import matches, node


def source_page(active=False, headers=None):
    page, guard, logger = Mock(), Mock(), Mock()
    tab = node()
    tab.get_attribute.return_value = "JOURNAL"
    tab.locator.return_value.inner_text.return_value = "12"
    hidden = node(False)
    tabs = matches(hidden, tab)
    active_tabs = matches(tab) if active else matches()
    table = node()
    header = Mock()
    header.all_inner_texts.return_value = headers or ["", "篇名", "作者", "刊名", "发表时间", "被引"]
    table.locator.side_effect = lambda selector: header if selector == S.TABLE_HEADERS else Mock(count=lambda: 12)
    count = node()
    count.inner_text.return_value = "共找到 12 条结果 1/1"
    nodes = {S.ACADEMIC_TAB: tabs, S.ACTIVE_SOURCE_TABS: active_tabs,
             S.RESULT_TABLE: table, S.RESULT_COUNT: count, S.ACTIVE_ACADEMIC_TAB: tab}
    page.locator.side_effect = lambda selector: nodes[selector]
    page.get_by_role.return_value.and_.return_value = tabs
    tab.click.side_effect = lambda: nodes.update({S.ACTIVE_SOURCE_TABS: matches(tab)})
    ui = SearchUI(page, guard, 1000)
    return page, guard, logger, tab, table, header, nodes, ui


@pytest.mark.parametrize("active", [True, False])
def test_journal_tab_must_be_active_and_hidden_duplicate_is_ignored(active, capsys):
    page, guard, logger, tab, table, _, _, ui = source_page(active)
    assert source.apply_academic_filter(page, guard, Settings(timeout_ms=1000), ui, logger) is table
    assert tab.click.call_count == int(not active)
    source.require_academic_results(page, table)
    assert "CNKI source type: 学术期刊\nAcademic journal filter: applied" in capsys.readouterr().out
    page.content.assert_not_called()


def test_active_tab_waits_for_mixed_table_to_finish_refreshing():
    page, guard, logger, _, table, header, _, ui = source_page(active=True)
    header.all_inner_texts.side_effect = [["题名", "来源", "数据库"], ["篇名", "刊名", "发表时间"]]
    assert source.apply_academic_filter(page, guard, Settings(timeout_ms=1000), ui, logger) is table
    page.wait_for_timeout.assert_called_once_with(200)


@pytest.mark.parametrize("headers", [["篇名", "来源"], ["篇名", "刊名", "数据库"]])
def test_active_tab_with_unconfirmed_table_times_out(monkeypatch, headers):
    page, guard, logger, _, _, _, _, ui = source_page(active=True, headers=headers)
    monkeypatch.setattr(source.time, "monotonic", Mock(side_effect=[0, 0, 0, 0, 2]))
    with pytest.raises(SelectorError, match=source.SOURCE_FILTER_ERROR):
        source.apply_academic_filter(page, guard, Settings(timeout_ms=1000), ui, logger)


def test_failed_tab_click_has_exact_source_error():
    page, guard, logger, tab, _, _, _, ui = source_page()
    tab.click.side_effect = PlaywrightTimeout("synthetic-private")
    with pytest.raises(SelectorError, match=source.SOURCE_FILTER_ERROR):
        source.apply_academic_filter(page, guard, Settings(timeout_ms=1000), ui, logger)


def test_zero_journal_results_require_both_visible_counts():
    page, guard, logger, tab, table, header, nodes, ui = source_page(active=True)
    table.is_visible.return_value = False
    nodes[S.RESULT_COUNT].inner_text.return_value = "共找到 0 条结果"
    tab.locator.return_value.inner_text.return_value = "0"
    assert source.apply_academic_filter(page, guard, Settings(timeout_ms=1000), ui, logger) is None


def test_lost_or_ambiguous_source_selection_is_rejected():
    page, _, _, tab, table, _, nodes, _ = source_page(active=True)
    other = node()
    other.get_attribute.return_value = "DISSERTATION"
    for active in (matches(), matches(other), matches(tab, other)):
        nodes[S.ACTIVE_SOURCE_TABS] = active
        with pytest.raises(SelectorError, match=source.SOURCE_FILTER_ERROR):
            source.require_academic_results(page, table)
