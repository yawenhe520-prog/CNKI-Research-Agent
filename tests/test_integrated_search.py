"""Synthetic acceptance cases for in-search qualification, never real exports."""
import csv
import json
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

from agent import build_parser, collect_query, print_search_confirmation
from app import search, selectors as S
from app.checkpoint import resume_checkpoint, save_checkpoint
from app.journal_metrics import JournalCache
from app.models import Paper, ReviewFilters, SearchQuery, Settings
from app.parser import ensure_paper_id
from app.review import load_query, qualify, resolve_task, run_review
from app.source_filter import SOURCE_FILTER_ERROR
from app.utils import AgentError, SelectorError, create_task, write_private_json
from tests.test_search import install_search_session


def query(**kwargs):
    return SearchQuery(**({"research_topic": "财政教育支出", "year_start": 2020,
                          "year_end": 2026, "target_qualified_results": 2} | kwargs))


def paper(index=0, **kwargs):
    result = Paper(**({"title": f"财政教育支出 Synthetic {index}", "journal": "Synthetic journal",
                      "year": 2024, "search_topic": "财政教育支出", "search_keywords": "",
                      "detail_url": f"https://example.invalid/article/{index}",
                      "source_type": "academic_journals_only", "relevance_score": 100,
                      "is_cssci": True, "is_pkucore": True, "composite_impact_factor": 2,
                      "citation_count": 3} | kwargs))
    ensure_paper_id(result)
    return result


STRICT = ReviewFilters(cssci_only=True, pkucore_only=True, min_composite_impact_factor=2,
                       min_relevance_score=70, min_citation_count=3)


@pytest.mark.parametrize("change,status,reason", [
    ({}, "qualified", None),
    ({"is_cssci": False}, "rejected", "非CSSCI"),
    ({"is_cssci": None}, "uncertain", "CSSCI属性无法确认"),
    ({"is_pkucore": False}, "rejected", "非北大核心"),
    ({"is_pkucore": None}, "uncertain", "北大核心属性无法确认"),
    ({"composite_impact_factor": 1.99}, "rejected", "复合影响因子不足"),
    ({"composite_impact_factor": None}, "uncertain", "复合影响因子缺失"),
    ({"relevance_score": 69.9}, "rejected", "相关性不足"),
    ({"citation_count": 2}, "rejected", "被引次数不足"),
    ({"citation_count": None}, "uncertain", "被引次数缺失"),
    ({"source_type": "newspaper"}, "rejected", "非学术期刊"),
    ({"source_type": None}, "uncertain", "学术期刊来源无法确认"),
    ({"year": 2019}, "rejected", "年份不符合"),
    ({"is_cssci": None, "composite_impact_factor": 1}, "rejected", "复合影响因子不足"),
])
def test_qualification_requires_evidence_and_keeps_definite_failures(change, status, reason):
    p = paper(**change)
    assert qualify(p, STRICT, query()) == status
    assert p.selected == (status == "qualified")
    if reason:
        assert reason in p.rejection_reason


@pytest.mark.parametrize("main,extended,accepted,status", [
    (False, True, False, "rejected"), (None, True, False, "rejected"),
    (False, True, True, "qualified"), (None, True, True, "qualified"),
    (True, None, True, "qualified"), (False, None, True, "uncertain"),
    (None, False, True, "uncertain"), (False, False, True, "rejected"),
])
def test_cssci_extended_requires_explicit_opt_in(main, extended, accepted, status):
    p = paper(is_cssci=main, is_cssci_extended=extended)
    assert qualify(p, ReviewFilters(cssci_only=True, cssci_extended_accepted=accepted), query()) == status


def test_optional_unknown_metrics_remain_na_without_blocking():
    p = paper(composite_impact_factor=None, is_cssci=None, is_pkucore=None, citation_count=None)
    assert qualify(p, ReviewFilters(), query()) == "qualified"
    assert p.composite_impact_factor is p.is_cssci is p.is_pkucore is p.citation_count is None


def test_interaction_order_thresholds_confirmation_and_saved_query(tmp_path, capsys):
    answers = iter(["数字经济", "企业创新,数字化转型", "2020", "2026", "y", "y", "y", "n", "2", "70", "30"])
    prompts = []
    q = collect_query(build_parser().parse_args(["search"]), Settings(), lambda prompt: prompts.append(prompt) or next(answers))
    assert ["学术期刊", "CSSCI", "北大核心", "CSCD", "复合影响因子", "相关性", "合格论文"] == [
        token for token, prompt in zip(["学术期刊", "CSSCI", "北大核心", "CSCD", "复合影响因子", "相关性", "合格论文"], prompts[4:]) if token in prompt]
    assert q.target_qualified_results == q.limit == 30 and q.candidate_limit is None
    assert q.filters.cssci_only and not q.filters.cssci_extended_accepted and q.filters.pkucore_only
    assert q.filters.min_composite_impact_factor == 2
    print_search_confirmation(q)
    output = capsys.readouterr().out
    for line in ("Research topic: 数字经济", "Years: 2020-2026", "CNKI source: 学术期刊 only",
                 "CSSCI only: Yes", "CSSCI Extended accepted: No", "PKU Core only: Yes",
                 "Minimum composite IF: 2.0", "Minimum relevance score: 70", "Minimum citations: 0",
                 "Target qualified papers: 30", q.readable_expression, q.expression):
        assert line in output
    task = create_task(q, tmp_path)
    assert load_query(task) == q
    assert "max_results" not in (task / "query.yaml").read_text()


def prepare_search(monkeypatch, task, pages):
    page, events = install_search_session(monkeypatch, task)
    tables = []
    for records in pages:
        table, rows, headers = Mock(), Mock(), Mock()
        headers.all_inner_texts.return_value = ["篇名", "刊名", "发表时间", "被引"]
        rows.count.return_value = len(records)
        rows.all_inner_texts.return_value = [p.title for p in records]
        rows.nth.side_effect = lambda index, records=records: Mock(paper=records[index])
        rows.first.inner_text.return_value = records[0].title if records else ""
        table.locator.side_effect = lambda selector, rows=rows, headers=headers: headers if selector == S.TABLE_HEADERS else rows
        tables.append(table)
    next_link = page.get_by_text.return_value.first
    next_link.is_visible.side_effect = [True] * (len(pages) - 1) + [False]
    next_link.is_enabled.return_value = True
    next_link.get_attribute.return_value = ""
    monkeypatch.setattr(search, "execute_search", lambda *args: tables[0] if tables else None)
    monkeypatch.setattr(search, "apply_academic_filter", lambda *args: tables[0] if tables else None)
    source_check = Mock()
    monkeypatch.setattr(search, "require_academic_results", source_check)
    monkeypatch.setattr(search, "wait_results", Mock(side_effect=tables[1:]))
    monkeypatch.setattr(search.SearchUI, "find", Mock())
    extracted = Mock(side_effect=lambda row, *args: row.paper)
    monkeypatch.setattr(search, "extract_row", extracted)
    monkeypatch.setattr(search, "enrich_detail", Mock())
    monkeypatch.setattr(search, "enrich_source_links", Mock())
    enriched = Mock()
    monkeypatch.setattr(search, "enrich_journal", enriched)
    monkeypatch.setattr(search, "JournalCache", lambda: JournalCache(task / "synthetic_cache.csv"))
    return next_link, extracted, enriched, source_check, events


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def test_search_continues_past_rejected_and_uncertain_candidates_to_target(monkeypatch, tmp_path):
    pages = [[paper(0, is_cssci=False), paper(1, is_cssci=None), paper(2)],
             [paper(3, composite_impact_factor=0), paper(4), paper(5)]]
    next_link, extracted, enriched, _, _ = prepare_search(monkeypatch, tmp_path, pages)
    search.run_search(query(filters=STRICT), Settings())
    assert next_link.click.call_count == 1
    assert extracted.call_count == 5 and enriched.call_count == 3
    assert [p["paper_id"] for p in read_csv(tmp_path / "literature.csv")] == [pages[0][2].paper_id, pages[1][1].paper_id]
    assert len(read_csv(tmp_path / "audit/uncertain.csv")) == 1
    assert len(read_csv(tmp_path / "audit/rejected.csv")) == 2
    workbook = load_workbook(tmp_path / "literature.xlsx")
    rows = list(workbook.active.values)
    title_column = rows[0].index("title")
    assert [row[title_column] for row in rows[1:]] == [pages[0][2].title, pages[1][1].title]
    workbook.close()
    saved = json.loads((tmp_path / "status.json").read_text())
    assert saved["status"] == "completed" and saved["records"] == 2 and saved["candidates_checked"] == 5
    assert saved["target_reached"] and saved["stop_reason"] == "target_reached"
    assert len(resume_checkpoint(tmp_path)[0]) == 5


def test_exhaustion_with_only_unknown_qualifications_is_not_success(monkeypatch, tmp_path):
    prepare_search(monkeypatch, tmp_path, [[paper(0, is_cssci=None)], [paper(1, is_cssci=None)]])
    search.run_search(query(filters=STRICT), Settings())
    assert read_csv(tmp_path / "literature.csv") == []
    assert len(read_csv(tmp_path / "audit/uncertain.csv")) == 2
    saved = json.loads((tmp_path / "status.json").read_text())
    assert saved["status"] == "no_qualified_results" and saved["records"] == 0
    assert not saved["target_reached"] and saved["stop_reason"] == "results_exhausted"


@pytest.mark.parametrize("dry_run,checked,qualified", [(True, 5, 0), (False, 7, 1)])
def test_normal_search_has_no_raw_cap_but_dry_run_retains_five_candidate_safety(monkeypatch, tmp_path, dry_run, checked, qualified):
    records = [paper(i, is_cssci=False) for i in range(6)] + [paper(6)]
    _, extracted, _, _, _ = prepare_search(monkeypatch, tmp_path, [records])
    search.run_search(query(filters=STRICT, dry_run=dry_run, target_qualified_results=1), Settings())
    assert extracted.call_count == checked
    assert len(read_csv(tmp_path / "literature.csv")) == qualified


def test_source_confirmation_failure_pauses_before_parsing(monkeypatch, tmp_path, capsys):
    _, extracted, _, _, events = prepare_search(monkeypatch, tmp_path, [[paper()]])
    monkeypatch.setattr(search, "apply_academic_filter", Mock(side_effect=SelectorError(SOURCE_FILTER_ERROR)))
    monkeypatch.setattr(search, "pause_debug", lambda *args: events.append("pause"))
    with pytest.raises(SelectorError, match=SOURCE_FILTER_ERROR):
        search.run_search(query(), Settings())
    extracted.assert_not_called()
    assert events == ["open", "pause", "close"]
    saved = json.loads((tmp_path / "status.json").read_text())
    assert saved["status"] == "failed" and saved["academic_journal_filter"] == "failed"
    assert SOURCE_FILTER_ERROR in capsys.readouterr().out
    assert not (tmp_path / "literature.csv").exists()


def test_source_loss_stops_before_next_candidate(monkeypatch, tmp_path):
    _, extracted, _, check, events = prepare_search(monkeypatch, tmp_path, [[paper(0), paper(1)]])
    check.side_effect = [None, None, SelectorError(SOURCE_FILTER_ERROR)]
    monkeypatch.setattr(search, "pause_debug", lambda *args: events.append("pause"))
    with pytest.raises(SelectorError, match=SOURCE_FILTER_ERROR):
        search.run_search(query(), Settings())
    assert extracted.call_count == 1 and len(read_csv(tmp_path / "literature.csv")) == 1
    assert json.loads((tmp_path / "status.json").read_text())["academic_journal_filter"] == "failed"


def test_repeat_page_stops_instead_of_looping(monkeypatch, tmp_path):
    _, extracted, _, _, events = prepare_search(monkeypatch, tmp_path, [[paper(0)], [paper(0)]])
    monkeypatch.setattr(search, "pause_debug", lambda *args: events.append("pause"))
    with pytest.raises(SelectorError, match="repeated a results page"):
        search.run_search(query(), Settings())
    assert extracted.call_count == 1


def test_resume_counts_qualified_papers_instead_of_all_completed_candidates(monkeypatch, tmp_path):
    existing = [paper(0, is_cssci=False), paper(1, is_cssci=None)]
    save_checkpoint(tmp_path, existing, {p.paper_id for p in existing})
    _, _, enriched, _, _ = prepare_search(monkeypatch, tmp_path, [existing + [paper(2), paper(3)]])
    search.run_search(query(filters=STRICT), Settings(), task=tmp_path)
    assert enriched.call_count == 2
    assert len(read_csv(tmp_path / "literature.csv")) == 2
    assert json.loads((tmp_path / "status.json").read_text())["candidates_checked"] == 4


def test_completed_resume_preserves_filter_status_without_opening_browser(monkeypatch, tmp_path):
    q = query(target_qualified_results=1)
    p = paper()
    save_checkpoint(tmp_path, [p], {p.paper_id})
    write_private_json(tmp_path / "status.json", {"date_filter_status": "applied", "academic_journal_filter": "applied"})
    monkeypatch.setattr(search, "browser_session", Mock(side_effect=AssertionError("Completed target needs no browser")))
    search.run_search(q, Settings(), task=tmp_path)
    saved = json.loads((tmp_path / "status.json").read_text())
    assert saved["date_filter_status"] == saved["academic_journal_filter"] == "applied"
    assert saved["status"] == "completed"


def test_old_mixed_source_checkpoint_requires_new_search(monkeypatch, tmp_path):
    p = paper(source_type=None)
    save_checkpoint(tmp_path, [p], {p.paper_id})
    with pytest.raises(AgentError, match="predates confirmed academic-journal filtering"):
        search.run_search(query(), Settings(), task=tmp_path)


def test_review_keeps_all_audit_candidates_available_without_changing_main_exports(monkeypatch, tmp_path):
    task = create_task(query(filters=STRICT), tmp_path)
    prepare_search(monkeypatch, task, [[paper(0), paper(1, is_cssci=None)]])
    search.run_search(query(filters=STRICT), Settings())
    before = (task / "literature.csv").read_bytes()
    run_review(task, ReviewFilters(), Settings(), cache=JournalCache(task / "synthetic_cache.csv"), enrich=False)
    assert (task / "literature.csv").read_bytes() == before
    reviewed = json.loads((task / "review_checkpoint.json").read_text())["papers"]
    assert len(reviewed) == 2
    assert resolve_task("latest", tmp_path) == task
