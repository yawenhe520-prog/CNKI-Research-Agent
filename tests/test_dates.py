"""Synthetic date controls exercise fallbacks without a browser or user state."""
import csv
import json
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app import dates, search, selectors as S
from app.models import Paper, Settings
from app.search_debug import SearchUI
from app.utils import AgentError, SelectorError, UserStopped
from tests.test_core import query
from tests.test_search import install_search_session, matches, node


def date_ui(editable=False):
    page, guard = Mock(), Mock()
    controls = {}
    for selector in (S.DATE_START, S.DATE_END):
        control = node()
        control.first = control
        control.all.return_value = [control]
        control.nth.return_value = control
        control.is_editable.return_value = editable
        control.value = ""
        control.fill.side_effect = lambda value, *, timeout, c=control: setattr(c, "value", value)

        def evaluate(script, *args, c=control):
            if args:
                c.value = args[0]
            return True

        control.evaluate.side_effect = evaluate
        control.input_value.side_effect = lambda *, timeout, c=control: c.value
        controls[selector] = control
    calendar = node(False)
    page.locator.side_effect = lambda selector: Mock(first=calendar) if selector == S.CALENDAR else controls[selector]
    return SearchUI(page, guard, 1000), controls


@pytest.mark.parametrize("editable", [True, False])
def test_direct_range_sends_events_and_avoids_picker(monkeypatch, editable):
    ui, controls = date_ui(editable)
    picker = Mock(side_effect=AssertionError("Direct entry should avoid the picker"))
    monkeypatch.setattr(dates, "set_picker_date", picker)
    dates.set_date_range(ui, query())
    assert [c.value for c in controls.values()] == ["2020-01-01", "2026-12-31"]
    assert ui.date_filter_status == "applied"
    for control in controls.values():
        assert [call.args[0] for call in control.dispatch_event.call_args_list] == ["input", "change", "blur"]
        assert control.fill.call_count == int(editable)


def test_failed_fill_falls_back_to_dom_value(monkeypatch, capsys):
    ui, controls = date_ui(True)
    controls[S.DATE_START].fill.side_effect = PlaywrightTimeout("not editable")
    monkeypatch.setattr(dates, "set_picker_date", Mock(side_effect=AssertionError("DOM fallback should work")))
    dates.set_date_range(ui, query())
    assert ui.date_filter_status == "applied"
    assert controls[S.DATE_START].value == "2020-01-01"
    assert controls[S.DATE_START].fill.call_count == 1
    assert "not editable" in capsys.readouterr().out


def test_event_rejection_uses_picker_and_verifies_range(monkeypatch):
    ui, controls = date_ui()
    controls[S.DATE_START].dispatch_event.side_effect = lambda event, **kwargs: setattr(controls[S.DATE_START], "value", "")

    def picker(ui, selector, year, month, day):
        controls[selector].value = f"{year:04d}-{month:02d}-{day:02d}"

    method = Mock(side_effect=picker)
    monkeypatch.setattr(dates, "set_picker_date", method)
    dates.set_date_range(ui, query())
    assert ui.date_filter_status == "applied"
    assert [call.args[1] for call in method.call_args_list] == [S.DATE_START, S.DATE_END]


def test_partial_range_is_cleared_before_skipping(monkeypatch, capsys):
    ui, controls = date_ui()
    end = controls[S.DATE_END]
    end.dispatch_event.side_effect = lambda event, **kwargs: setattr(end, "value", "")
    picker = Mock(side_effect=PlaywrightTimeout("intercepts pointer events"))
    monkeypatch.setattr(dates, "set_picker_date", picker)
    dates.set_date_range(ui, query())
    assert ui.date_filter_status == "skipped"
    assert [c.value for c in controls.values()] == ["", ""]
    assert picker.call_count == 1
    assert "date_filter_status = skipped" in capsys.readouterr().out


def test_failed_clear_cannot_claim_skipped_range(monkeypatch):
    ui, controls = date_ui()
    controls[S.DATE_START].dispatch_event.side_effect = lambda event, **kwargs: setattr(controls[S.DATE_START], "value", "2021-01-01")
    monkeypatch.setattr(dates, "set_picker_date", Mock(side_effect=SelectorError("Picker failed")))
    with pytest.raises(SelectorError, match="did not persist"):
        dates.set_date_range(ui, query())
    assert ui.date_filter_status == "failed"


def test_manual_access_stop_is_never_skipped(monkeypatch):
    ui, _ = date_ui()
    ui.guard.check.side_effect = UserStopped("Manual stop")
    picker = Mock()
    monkeypatch.setattr(dates, "set_picker_date", picker)
    with pytest.raises(UserStopped):
        dates.set_date_range(ui, query())
    picker.assert_not_called()
    assert ui.date_filter_status != "skipped"


def test_date_click_reports_readiness_and_concrete_error_without_secrets(capsys):
    page, control = Mock(), node()
    control.count.return_value = 1
    control.is_enabled.return_value = True
    control.bounding_box.return_value = {"x": 10, "y": 20, "width": 40, "height": 24}
    control.click.side_effect = PlaywrightTimeout('Timeout 3000ms exceeded. <div data-token="synthetic-private"> intercepts pointer events at https://example.invalid/?token=synthetic-private')
    group = matches(control)
    group.first = control
    page.locator.return_value = group
    ui = SearchUI(page, Mock(), 30000)
    with pytest.raises(PlaywrightTimeout):
        dates.click_date(ui, "Calendar option", "synthetic-year-selector")
    control.click.assert_called_once_with(timeout=3000)
    output = capsys.readouterr().out
    for value in ("attached=True", "visible=True", "enabled=True", "bounding_box=", "intercepts pointer events", "timeout 3000ms exceeded"):
        assert value in output
    assert "synthetic-private" not in output


@pytest.mark.parametrize("attached,visible,enabled,bounds", [
    (False, False, False, None),
    (True, False, True, None),
    (True, True, False, {"x": 10, "y": 20, "width": 40, "height": 24}),
])
def test_date_click_rejects_unusable_controls(attached, visible, enabled, bounds):
    page, control = Mock(), node(visible)
    control.count.return_value = int(attached)
    control.is_enabled.return_value = enabled
    control.bounding_box.return_value = bounds
    group = matches(control) if attached else matches()
    group.first = control
    page.locator.return_value = group
    with pytest.raises(SelectorError, match="not actionable"):
        dates.click_date(SearchUI(page, Mock(), 1000), "Calendar option", "synthetic-year-selector")
    control.click.assert_not_called()


@pytest.mark.parametrize("target_y,delta", [(50, -120), (300, 120)])
def test_calendar_re_resolves_option_after_scrolling(monkeypatch, target_y, delta):
    ui, menu, old_option, new_option = Mock(), Mock(), Mock(), Mock()
    ui.timeout_ms = 1000
    monkeypatch.setattr(dates, "date_control", Mock(side_effect=[menu, old_option, menu, new_option]))
    menu.bounding_box.return_value = {"y": 100, "height": 160}
    old_option.bounding_box.return_value = {"y": target_y, "height": 24}
    new_option.bounding_box.return_value = {"y": 125, "height": 24}
    click = Mock()
    monkeypatch.setattr(dates, "click_date", click)
    dates.select_calendar_option(ui, S.CALENDAR_YEAR, S.CALENDAR_YEAR_MENU, S.CALENDAR_YEAR_OPTION.format(year=2020))
    ui.page.mouse.wheel.assert_called_once_with(0, delta)
    assert click.call_count == 2
    old_option.click.assert_not_called()
    assert 'data-value="2020"' in click.call_args.args[2]


def test_calendar_scrolling_has_finite_attempt_limit(monkeypatch):
    ui, menu, option = Mock(), Mock(), Mock()
    ui.timeout_ms = 1000
    monkeypatch.setattr(dates, "click_date", Mock())
    monkeypatch.setattr(dates, "date_control", Mock(side_effect=[menu, option] * 25))
    monkeypatch.setattr(dates.time, "monotonic", lambda: 0)
    menu.bounding_box.return_value = {"y": 100, "height": 160}
    option.bounding_box.return_value = {"y": 50, "height": 24}
    with pytest.raises(SelectorError, match="bounded scrolling"):
        dates.select_calendar_option(ui, S.CALENDAR_YEAR, S.CALENDAR_YEAR_MENU, S.CALENDAR_YEAR_OPTION.format(year=2020))
    assert ui.page.mouse.wheel.call_count == 25
    option.click.assert_not_called()


@pytest.mark.parametrize("date_status,record_year,detail_year", [("skipped", 2019, 2019), ("skipped", 2024, 2019), ("applied", 2019, 2019), ("applied", 2024, 2019)])
def test_skipped_date_filter_audits_old_years_and_applied_filter_still_stops(monkeypatch, tmp_path, date_status, record_year, detail_year):
    page, _ = install_search_session(monkeypatch, tmp_path)
    table, rows, headers = Mock(), Mock(), matches()
    headers.all_inner_texts.return_value = ["题名", "发表时间"]
    rows.count.return_value = 20
    rows.all_inner_texts.return_value = ["synthetic"]
    table.locator.side_effect = lambda selector: headers if selector == S.TABLE_HEADERS else rows

    def execute(page, query, settings, guard, ui):
        ui.date_filter_status = date_status
        return table

    monkeypatch.setattr(search, "execute_search", execute)
    monkeypatch.setattr(search, "apply_academic_filter", lambda *args: table)
    monkeypatch.setattr(search, "require_academic_results", Mock())
    monkeypatch.setattr(search, "enrich_journal", Mock())
    monkeypatch.setattr(search.SearchUI, "find", Mock())
    counter = iter(range(20))
    monkeypatch.setattr(search, "extract_row", lambda *args: Paper(title="Synthetic record", year=record_year, detail_url=f"https://example.invalid/article/{next(counter)}", search_topic="Synthetic", search_keywords="Synthetic"))
    monkeypatch.setattr(search, "enrich_detail", lambda detail, paper: setattr(paper, "year", detail_year))
    monkeypatch.setattr(search, "enrich_source_links", Mock())
    if date_status == "skipped":
        search.run_search(query(dry_run=True), Settings())
        with (tmp_path / "literature.csv").open(encoding="utf-8-sig") as stream:
            records = list(csv.DictReader(stream))
        assert records == []
        with (tmp_path / "audit/rejected.csv").open(encoding="utf-8-sig") as stream:
            rejected = list(csv.DictReader(stream))
        assert len(rejected) == 5 and all(row["year"] == "2019" for row in rejected)
        expected = {"status": "no_qualified_results", "records": 0, "date_filter_status": "skipped"}
    else:
        with pytest.raises(AgentError, match="out-of-range"):
            search.run_search(query(dry_run=True), Settings())
        expected = {"status": "failed", "records": 0, "date_filter_status": "applied"}
    saved = json.loads((tmp_path / "status.json").read_text())
    assert {key: saved[key] for key in expected} == expected
