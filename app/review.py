"""Resume enrichment, apply user thresholds, and produce an auditable review."""
import csv
import json
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import yaml

from app.journal_metrics import JournalCache, apply_metric, enrich_journal
from app.models import Paper, ReviewFilters, SearchQuery
from app.parser import ensure_paper_id
from app.scoring import score_paper
from app.session import has_saved_session
from app.utils import AgentError, OUTPUT_ROOT, STATE_PATH, setup_logging, write_private_json


def resolve_task(value=None, output_root=OUTPUT_ROOT):
    if not value or value.lower() in {"latest", "最近一次"}:
        tasks = [path for path in output_root.iterdir() if path.is_dir() and (path / "query.yaml").is_file() and ((path / "literature.csv").is_file() or (path / "checkpoint.json").is_file())] if output_root.is_dir() else []
        if not tasks:
            raise AgentError("No saved searches found.")
        return max(tasks, key=lambda path: path.name)
    path = Path(value).expanduser()
    if not path.is_dir():
        path = output_root / value
    if not (path / "query.yaml").is_file():
        raise AgentError("Search directory/search_id does not contain query.yaml.")
    return path.resolve()


def load_query(task):
    data = yaml.safe_load((task / "query.yaml").read_text(encoding="utf-8"))
    for key in ("search_expression", "readable_expression", "effective_max_results", "effective_qualified_target", "candidate_limit", "database", "cnki_native_filters", "local_filters"):
        data.pop(key, None)
    return SearchQuery.model_validate(data)


def load_papers(task):
    if (task / "checkpoint.json").is_file():
        data = json.loads((task / "checkpoint.json").read_text(encoding="utf-8"))
        papers = [Paper.model_validate(row) for row in data["papers"]]
        for paper in papers:
            if paper.paper_id not in data["completed_ids"] and "搜索中断，记录待完成" not in (paper.metadata_issues or ""):
                paper.metadata_issues = ";".join(filter(None, [paper.metadata_issues, "搜索中断，记录待完成"]))
        return papers
    path = task / "literature.csv"
    if not path.is_file():
        raise AgentError("This search has no saved literature records.")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        papers = []
        for row in csv.DictReader(stream):
            values = {k: (None if v in ("", "NA") and k not in {"search_topic", "search_keywords"} else v)
                      for k, v in row.items() if k in Paper.model_fields}
            papers.append(Paper.model_validate(values))
        return papers


def filter_reasons(paper, filters, query):
    reasons, manual = [], []
    if paper.metadata_issues:
        manual.append(paper.metadata_issues)
    if paper.journal_metric_match_status == "uncertain":
        manual.append("期刊匹配或指标来源不确定")
    if not paper.title or not paper.journal or paper.year is None or (paper.year and paper.year > datetime.now().year):
        manual.append("元数据异常或缺失")
    if paper.year is not None and not query.year_start <= paper.year <= query.year_end:
        reasons.append("年份不符合")
    if paper.relevance_score is None:
        manual.append("相关性评分缺失")
    elif paper.relevance_score < filters.min_relevance_score:
        if paper.relevance_evidence_incomplete and not paper.abstract:
            manual.append("相关性待核验（摘要缺失）")
        else:
            reasons.append("相关性不足")
    if filters.min_composite_impact_factor is not None and paper.composite_impact_factor is not None and paper.composite_impact_factor < filters.min_composite_impact_factor:
        reasons.append("复合影响因子不足")
    cssci = paper.is_cssci
    if filters.cssci_extended_accepted:
        cssci = True if cssci is True or paper.is_cssci_extended is True else False if cssci is False and paper.is_cssci_extended is False else None
    elif paper.is_cssci_extended is True and cssci is not True:
        cssci = False
    for required, actual, label, native in (
        (filters.cssci_only, cssci, "CSSCI", paper.cnki_cssci_filter_applied),
        (filters.pkucore_only, paper.is_pkucore, "北大核心", paper.cnki_pkucore_filter_applied),
        (filters.cscd_only, paper.is_cscd, "CSCD", paper.cnki_cscd_filter_applied),
    ):
        if native:
            continue  # Per-search native evidence is independent of cached journal badges.
        if required and actual is False:
            reasons.append("非" + label)
        elif required and actual is None:
            manual.append(label + "属性无法确认")
    if filters.min_citation_count > 0:
        if paper.citation_count is None:
            manual.append("被引次数缺失")
        elif paper.citation_count < filters.min_citation_count:
            reasons.append("被引次数不足")
    return reasons, manual


def classify(paper, filters, query):
    reasons, manual = filter_reasons(paper, filters, query)
    # Preserve the separate review command's missing-IF categories.
    status = "manual_review" if manual else "rejected" if reasons else "unknown_if" if paper.composite_impact_factor is None else "selected"
    if paper.composite_impact_factor is None:
        manual.append("复合影响因子缺失，待核验")
    paper.review_status = status
    paper.rejection_reason = ";".join(dict.fromkeys(reasons + manual)) or None
    paper.selected = status == "selected"
    return status


def qualify(paper, filters, query):
    """Search eligibility: only required missing evidence blocks qualification."""
    reasons, manual = filter_reasons(paper, filters, query)
    if paper.source_type is None:
        manual.append("学术期刊来源无法确认")
    elif paper.source_type != "academic_journals_only":
        reasons.append("非学术期刊")
    if filters.min_composite_impact_factor is not None and paper.composite_impact_factor is None:
        manual.append("复合影响因子缺失，待核验")
    paper.filter_status = "rejected" if reasons else "uncertain" if manual else "qualified"
    paper.review_status = {"rejected": "rejected", "uncertain": "manual_review", "qualified": "selected"}[paper.filter_status]
    if paper.filter_status == "uncertain" and paper.composite_impact_factor is None and not any(reason != "复合影响因子缺失，待核验" for reason in manual):
        paper.review_status = "unknown_if"
    paper.rejection_reason = ";".join(dict.fromkeys(reasons + manual)) or None
    paper.selected = paper.filter_status == "qualified"
    return paper.filter_status


def collect_filters(read_input=input):
    from pydantic import ValidationError
    while True:
        try:
            factor = read_input("最低复合影响因子 [回车不限]: ").strip()
            cssci = read_input("仅 CSSCI？ [y/N]: ").strip().lower()
            pkucore = read_input("仅北大核心？ [y/N]: ").strip().lower()
            cscd = read_input("仅 CSCD？ [y/N]: ").strip().lower()
            if any(answer not in {"", "y", "yes", "n", "no"} for answer in (cssci, pkucore, cscd)):
                raise ValueError("Answer y or n.")
            relevance = read_input("最低相关性评分 [70]: ").strip() or "70"
            citations = read_input("最低被引次数 [0]: ").strip() or "0"
            return ReviewFilters(min_composite_impact_factor=factor or None, cssci_only=cssci in {"y", "yes"}, pkucore_only=pkucore in {"y", "yes"}, cscd_only=cscd in {"y", "yes"}, min_relevance_score=relevance, min_citation_count=citations)
        except (ValueError, ValidationError):
            print("Invalid review thresholds. Use nonnegative numbers; relevance must be 0–100.")


def run_review(task, filters, settings, *, cache=None, enrich=True):
    from app.browser import browser_session
    from app.exporter import export_filter_report

    query = load_query(task)
    papers = load_papers(task)
    if not papers:
        raise AgentError("No real records available for review.")
    logger = setup_logging(task)
    cache = cache if cache is not None else JournalCache()
    progress_path = task / "review_checkpoint.json"
    previous = json.loads(progress_path.read_text(encoding="utf-8")) if progress_path.is_file() else {"papers": []}
    saved = {row["paper_id"]: row for row in previous["papers"]}
    processed = []
    browser = None
    write_private_json(task / "review_status.json", {"status": "in_progress", "records": 0, "filters": filters.model_dump()})
    with ExitStack() as stack:
        for paper in papers:
            ensure_paper_id(paper)
            if paper.user_keywords is None:
                paper.user_keywords = "; ".join(query.user_keywords) or None
            if paper.generated_keywords is None:
                paper.generated_keywords = "; ".join(query.generated_keywords) or None
            metric, status = cache.find(paper)
            if metric is not None or status == "uncertain":
                apply_metric(paper, metric, status)
            elif enrich and paper.paper_id not in saved and paper.journal:
                if settings.browser_mode == "external_cdp":
                    from app.external_browser import require_external_browser
                    require_external_browser(STATE_PATH)
                if not has_saved_session(STATE_PATH, settings.active_browser_engine, settings.browser_mode):
                    raise AgentError("Journal enrichment needs the saved institutional session. Run: python agent.py login")
                if browser is None:
                    browser = stack.enter_context(browser_session(settings, logger))
                context, guard = browser
                enrich_journal(context, guard, paper, cache, settings, logger)
            score_paper(paper, query)
            if paper.source_type is not None or paper.filter_status is not None:
                qualify(paper, filters, query)
            else:
                classify(paper, filters, query)
            processed.append(paper)
            saved[paper.paper_id] = paper.model_dump()
            write_private_json(progress_path, {"papers": list(saved.values())})
            write_private_json(task / "review_status.json", {"status": "in_progress", "records": len(processed), "filters": filters.model_dump()})
            print(f"Review {len(processed)}/{len(papers)}: {paper.title} | {paper.review_status} | relevance={paper.relevance_score}")
    report = export_filter_report(processed, cache, task)
    write_private_json(task / "review_status.json", {"status": "completed", "records": len(processed), "filters": filters.model_dump(), "report": report.name})
    from app.selection import ensure_selection
    ensure_selection(task)
    print(f"Review complete: {report}")
    return report
