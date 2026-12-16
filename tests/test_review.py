import json
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook
from app.exporter import export_filter_report, export_results
from app.journal_metrics import JournalCache, JournalMetric
from app.models import Paper, SearchQuery, Settings
from app.review import ReviewFilters, classify, collect_filters, resolve_task, run_review
from app.utils import create_task


def paper(**kwargs):
    return Paper(**({"title":"测试", "journal":"测试期刊", "year":2024, "search_topic":"测试", "search_keywords":"NA", "relevance_score":80, "composite_impact_factor":2.0} | kwargs))


def query():
    return SearchQuery(research_topic="测试", year_start=2020, year_end=2026)


@pytest.mark.parametrize("factor,status", [(2,"selected"),(1.99,"rejected"),(None,"unknown_if"),(0,"rejected")])
def test_if_threshold_and_na(factor, status):
    p=paper(composite_impact_factor=factor)
    assert classify(p, ReviewFilters(min_composite_impact_factor=2), query()) == status
    assert p.selected == (status == "selected")
    if factor is None:
        assert "不足" not in p.rejection_reason


@pytest.mark.parametrize("value,status", [(True,"selected"),(False,"rejected"),(None,"manual_review")])
def test_cssci_requires_evidence(value, status):
    p=paper(is_cssci=value)
    assert classify(p, ReviewFilters(cssci_only=True), query()) == status


def test_multiple_rejections_and_uncertain_precedence():
    p=paper(composite_impact_factor=1, relevance_score=20, year=2019, citation_count=0, is_pkucore=False)
    classify(p, ReviewFilters(min_composite_impact_factor=2, pkucore_only=True, min_citation_count=1), query())
    assert p.review_status == "rejected"
    for reason in ["复合影响因子不足", "相关性不足", "年份不符合", "被引次数不足", "非北大核心"]:
        assert reason in p.rejection_reason.split(";")
    p.journal_metric_match_status = "uncertain"
    assert classify(p, ReviewFilters(), query()) == "manual_review"


def test_missing_citation_zero_threshold_does_not_assume_zero():
    p=paper(citation_count=None)
    assert classify(p, ReviewFilters(), query()) == "selected"
    assert classify(p, ReviewFilters(min_citation_count=1), query()) == "manual_review"


def test_dynamic_review_prompts():
    answers=iter(["", "y", "n", "n", "83", "12"])
    filters=collect_filters(lambda _:next(answers))
    assert filters.min_composite_impact_factor is None
    assert filters.cssci_only and filters.min_relevance_score==83 and filters.min_citation_count==12


def test_report_sheets_editable_selection_sources_and_na(tmp_path):
    cache=JournalCache(tmp_path/'cache.csv')
    cache.put(JournalMetric(journal_name="测试期刊", source_url="https://navi.cnki.net/knavi/detail"))
    records=[paper(),paper(title="=SUM(1,1)",composite_impact_factor=None,relevance_score=0),paper(title="Ambiguous",journal_metric_match_status="uncertain")]
    for p in records: classify(p,ReviewFilters(),query())
    path=export_filter_report(records,cache,tmp_path)
    workbook=load_workbook(path)
    assert workbook.sheetnames==['Selected','Rejected','Unknown_IF','Manual_Review','Journal_Metrics']
    assert workbook['Selected']['A2'].value is True
    assert workbook['Selected'].data_validations.dataValidation[0].formula1=='"TRUE,FALSE"'
    assert workbook['Unknown_IF']['B2'].value=='=SUM(1,1)' and workbook['Unknown_IF']['B2'].data_type=='s'
    assert workbook['Unknown_IF']['H2'].value=='NA'
    assert workbook['Rejected'].max_row==2 and workbook['Manual_Review'].max_row==2
    assert workbook['Journal_Metrics'].max_row==2
    assert workbook['Selected'].freeze_panes=='C2'
    workbook.close()
    export_filter_report(records,cache,tmp_path)
    assert len(list(tmp_path.glob('filter_report_previous_*.xlsx')))==1


def test_review_existing_search_from_cache_and_repeat_without_browser(tmp_path,monkeypatch):
    task=create_task(query(),tmp_path/'searches')
    export_results([paper()],task)
    cache=JournalCache(tmp_path/'cache.csv')
    cache.put(JournalMetric(journal_name="测试期刊",composite_impact_factor=3,impact_factor_year=2025,source_url="https://navi.cnki.net/knavi/detail"))
    monkeypatch.setattr('app.browser.browser_session',lambda *args:pytest.fail('cached journal must not open browser'))
    assert resolve_task('latest',tmp_path/'searches')==task
    run_review(task,ReviewFilters(),Settings(),cache=cache)
    run_review(task,ReviewFilters(min_composite_impact_factor=4),Settings(),cache=cache)
    progress=json.loads((task/'review_checkpoint.json').read_text())
    assert progress['papers'][0]['review_status']=='rejected'
    assert progress['papers'][0]['paper_id']
