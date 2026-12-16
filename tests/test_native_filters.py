"""Native CNKI source filters and cost-ordered candidate screening."""
from unittest.mock import Mock

import pytest
import yaml

from agent import build_parser, collect_query
from app import native_filters as native, search, selectors as S
from app.journal_metrics import JournalCache
from app.models import ReviewFilters, Settings
from app.review import qualify
from app.search_debug import SearchUI
from app.utils import SelectorError, UserStopped, create_task
from tests.test_integrated_search import paper, query
from tests.test_search import matches, node


def controls_fixture():
    page, guard = Mock(), Mock()
    active = node()
    active.get_attribute.return_value = "JOURNAL"
    all_control, news = node(), node()
    states = {"all": True, "news": True}
    controls = {}
    for code in ("LYBSM", "SI", "EI", "HX", "CSI", "CSD", "AMI"):
        control = node()
        states[code] = code == "SI"  # Clear a stale category not offered by our CLI.
        control.is_checked.side_effect = lambda code=code: states[code]
        control.get_attribute.side_effect = lambda attr, code=code: code
        control.uncheck.side_effect = lambda code=code: states.update({code: False})
        control.check.side_effect = lambda code=code: states.update({code: True, "all": False})
        control.all.return_value = [control]
        control.nth.return_value = control
        controls[code] = control
    for control, key in ((all_control, "all"), (news, "news")):
        control.all.return_value = [control]
        control.nth.return_value = control
        control.is_checked.side_effect = lambda key=key: states[key]
        control.uncheck.side_effect = lambda key=key: states.update({key: False})
        control.check.side_effect = lambda key=key: states.update({key: True})
    labels = {"全部期刊": all_control, "包含资讯": news, **{label: controls[code] for label, code in native.CATEGORIES.values()}}
    page.get_by_label.side_effect = lambda name, **kw: labels[name]
    page.locator.side_effect = lambda selector: page if selector == "#ModuleSearch" else matches(active) if selector == S.ACTIVE_SOURCE_TABS else matches(*controls.values()) if selector == S.NATIVE_CATEGORIES else matches()
    ui = SearchUI(page, guard, 1000)
    return ui, states, controls


@pytest.mark.parametrize("flags,expected,residual", [
    ({}, None, []), ({"cssci_only": True}, "cssci", []),
    ({"pkucore_only": True}, "pkucore", []), ({"cscd_only": True}, "cscd", []),
    ({"cssci_only": True, "pkucore_only": True, "cscd_only": True}, "cssci", ["pkucore", "cscd"]),
    ({"pkucore_only": True, "cscd_only": True}, "pkucore", ["cscd"]),
    ({"cssci_only": True, "cssci_extended_accepted": True}, None, ["cssci"]),
])
def test_one_native_category_preserves_and_semantics(flags, expected, residual, tmp_path):
    q = query(filters=ReviewFilters(**flags))
    config = native.filter_configuration(q)
    assert [k for k, v in config["cnki_native_filters"].items() if v] == ([expected] if expected else [])
    assert [key for key in native.CATEGORIES if config["local_filters"][key + "_only"]] == residual
    task = create_task(q, tmp_path)
    saved = yaml.safe_load((task / 'query.yaml').read_text())
    for key, value in config.items():
        assert saved[key] == value


@pytest.mark.parametrize("flags,code", [({}, None), ({"cssci_only": True}, "CSI"), ({"pkucore_only": True}, "HX"), ({"cscd_only": True}, "CSD")])
def test_native_controls_clear_stale_choices_verify_checks_and_do_not_infer_badges(flags, code):
    ui, states, controls = controls_fixture()
    q = query(filters=ReviewFilters(**flags))
    plan = native.set_native_filters(ui, q)
    assert [key for key in controls if states[key]] == ([code] if code else [])
    assert states['all'] == (code is None) and not states['news']
    assert ui.native_filter_status == 'configured'
    assert not any(ui.native_filters.values())  # Not yet accepted as result evidence.
    assert native.confirm_native_filters(ui, q) == plan
    assert ui.native_filter_status == 'applied'


@pytest.mark.parametrize('tamper', ['CSI', 'SI', 'all', 'news'])
def test_submitted_filter_mismatch_stops_instead_of_claiming_applied(tamper):
    ui, states, _ = controls_fixture()
    q = query(filters=ReviewFilters(cssci_only=True))
    native.set_native_filters(ui, q)
    states[tamper] = not states[tamper]
    with pytest.raises(SelectorError, match='native source filters could not be confirmed'):
        native.confirm_native_filters(ui, q)
    assert not any(ui.native_filters.values())


def test_declining_journal_only_cancels_before_search():
    args = build_parser().parse_args(['search', '--topic', 'Test', '--keywords', '', '--year-start', '2020', '--year-end', '2026'])
    with pytest.raises(UserStopped, match='requires academic journals'):
        collect_query(args, Settings(), lambda prompt: 'n')


def test_native_cssci_is_primary_evidence_but_additional_core_still_requires_proof():
    p = paper(is_cssci=None, is_pkucore=None, cnki_cssci_filter_applied=True)
    assert qualify(p, ReviewFilters(cssci_only=True), query()) == 'qualified'
    assert qualify(p, ReviewFilters(cssci_only=True, pkucore_only=True), query()) == 'uncertain'
    p.is_pkucore = False
    assert qualify(p, ReviewFilters(cssci_only=True, pkucore_only=True), query()) == 'rejected'
    p.is_pkucore = True
    assert qualify(p, ReviewFilters(cssci_only=True, pkucore_only=True), query()) == 'qualified'
    assert p.is_cssci is None  # Native result evidence must never pollute the journal cache.


def test_cscd_local_and_native_evidence():
    p = paper(is_cscd=None)
    f = ReviewFilters(cscd_only=True)
    assert qualify(p, f, query()) == 'uncertain'
    p.cnki_cscd_filter_applied = True
    assert qualify(p, f, query()) == 'qualified'


def screen(monkeypatch, tmp_path, p, *, detail=None, factor=3):
    context, guard, page, logger = Mock(), Mock(), Mock(), Mock()
    ui = SearchUI(page, guard, 1000)
    events = []
    def read(*args):
        events.append('detail')
        if detail is not None:
            p.abstract = detail
    def journal(*args):
        events.append('journal')
        p.composite_impact_factor = factor
    monkeypatch.setattr(search, 'read_candidate_detail', read)
    monkeypatch.setattr(search, 'enrich_journal', journal)
    q = query(filters=ReviewFilters(cssci_only=True, min_composite_impact_factor=2, min_relevance_score=50))
    search.screen_candidate(context, guard, page, p, q, Settings(), ui, JournalCache(tmp_path/'cache.csv'), logger)
    return events


def test_low_relevance_reads_abstract_then_skips_if(monkeypatch, tmp_path):
    p = paper(title='机械设计', is_cssci=None, cnki_cssci_filter_applied=True)
    events = screen(monkeypatch, tmp_path, p, detail='本文研究机械轴承与制造工艺。')
    assert events == ['detail'] and p.filter_status == 'rejected'


def test_abstract_can_rescue_title_only_score_before_if(monkeypatch, tmp_path):
    p = paper(title='地方政府的选择', is_cssci=None, cnki_cssci_filter_applied=True)
    events = screen(monkeypatch, tmp_path, p, detail='本文研究财政教育支出对区域发展的影响。')
    assert events == ['detail', 'journal'] and p.filter_status == 'qualified'
    assert p.relevance_score == 85


def test_missing_abstract_is_uncertain_and_does_not_trigger_if(monkeypatch, tmp_path):
    p = paper(title='地方政府的选择', is_cssci=None, cnki_cssci_filter_applied=True)
    assert screen(monkeypatch, tmp_path, p) == ['detail']
    assert p.filter_status == 'uncertain' and '摘要缺失' in p.rejection_reason


@pytest.mark.parametrize('factor,status', [(1.99, 'rejected'), (None, 'uncertain'), (2, 'qualified')])
def test_clear_title_checks_if_before_full_details(monkeypatch, tmp_path, factor, status):
    p = paper(is_cssci=None, cnki_cssci_filter_applied=True)
    events = screen(monkeypatch, tmp_path, p, factor=factor)
    assert events == (['journal', 'detail'] if status == 'qualified' else ['journal'])
    assert p.filter_status == status


def test_journal_year_adapter_uses_existing_events_and_verifies_values(monkeypatch):
    ui = SearchUI(Mock(), Mock(), 1000)
    controls = {S.JOURNAL_YEAR_START: Mock(), S.JOURNAL_YEAR_END: Mock()}
    values = {}
    def enter(ui, selector, value, **kwargs):
        values[selector] = value
    for selector, control in controls.items():
        control.input_value.side_effect = lambda selector=selector: values.get(selector, '')
    ui.page.locator.side_effect = lambda selector: controls[selector]
    monkeypatch.setattr(native, 'enter_date', enter)
    native.set_journal_years(ui, query())
    assert values == {S.JOURNAL_YEAR_START: '2020', S.JOURNAL_YEAR_END: '2026'}
    assert ui.date_filter_status == 'applied'


def test_journal_year_adapter_clears_both_after_failed_entry(monkeypatch):
    ui = SearchUI(Mock(), Mock(), 1000)
    controls = {S.JOURNAL_YEAR_START: Mock(), S.JOURNAL_YEAR_END: Mock()}
    values = {}
    def enter(ui, selector, value, **kwargs):
        if selector == S.JOURNAL_YEAR_END and value:
            raise SelectorError('Synthetic rejection')
        values[selector] = value
    for selector, control in controls.items():
        control.input_value.side_effect = lambda selector=selector: values.get(selector, '')
    ui.page.locator.side_effect = lambda selector: controls[selector]
    monkeypatch.setattr(native, 'enter_date', enter)
    native.set_journal_years(ui, query())
    assert set(values.values()) == {''} and ui.date_filter_status == 'skipped'


def test_search_native_evidence_allows_five_qualified_exports_without_badge_guessing(monkeypatch, tmp_path):
    import json
    from openpyxl import load_workbook
    from tests.test_integrated_search import prepare_search, read_csv
    records = [paper(i, is_cssci=None, composite_impact_factor=None) for i in range(7)]
    prepare_search(monkeypatch, tmp_path, [records])
    def confirm(ui, q):
        ui.native_filters = {'cssci': True, 'pkucore': False, 'cscd': False}
        ui.native_filter_status = 'applied'
    def enrich(context, guard, p, cache, settings, logger):
        p.composite_impact_factor = None if p is records[0] else 1.5 if p is records[1] else 2.5
    monkeypatch.setattr(search, 'confirm_native_filters', confirm)
    monkeypatch.setattr(search, 'enrich_journal', enrich)
    q = query(target_qualified_results=5, filters=ReviewFilters(cssci_only=True, min_composite_impact_factor=2, min_relevance_score=50))
    search.run_search(q, Settings())
    selected = read_csv(tmp_path / 'literature.csv')
    assert len(selected) == 5
    assert all(row['cnki_cssci_filter_applied'] == 'True' and row['is_cssci'] == 'NA' and float(row['composite_impact_factor']) >= 2 for row in selected)
    assert len(read_csv(tmp_path / 'audit/uncertain.csv')) == len(read_csv(tmp_path / 'audit/rejected.csv')) == 1
    book = load_workbook(tmp_path / 'literature.xlsx')
    assert book.active.max_row == 6
    book.close()
    status = json.loads((tmp_path / 'status.json').read_text())
    assert status['status'] == 'completed' and status['candidates_checked'] == 7
    assert status['cnki_native_filters_applied'] == {'cssci': True, 'pkucore': False, 'cscd': False}


def test_unconfirmed_native_conditions_pause_before_candidate_parsing(monkeypatch, tmp_path):
    from tests.test_integrated_search import prepare_search
    _, extracted, _, _, events = prepare_search(monkeypatch, tmp_path, [[paper()]])
    monkeypatch.setattr(search, 'confirm_native_filters', Mock(side_effect=SelectorError('CNKI native source filters could not be confirmed')))
    monkeypatch.setattr(search, 'pause_debug', lambda *args: events.append('pause'))
    with pytest.raises(SelectorError, match='native source filters'):
        search.run_search(query(), Settings())
    extracted.assert_not_called()
    assert events == ['open', 'pause', 'close']


def test_journal_year_clear_failure_does_not_claim_skipped(monkeypatch):
    ui = SearchUI(Mock(), Mock(), 1000)
    monkeypatch.setattr(native, 'enter_date', Mock(side_effect=SelectorError('Synthetic failed clear')))
    with pytest.raises(SelectorError):
        native.set_journal_years(ui, query())
    assert ui.date_filter_status == 'failed'
