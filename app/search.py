import json
import re
import time

from playwright.sync_api import Error as PlaywrightError

from app import selectors as S
from app.browser import browser_session, navigate, search_entry
from app.dates import set_date_range
from app.exporter import export_audit, export_filter_report, export_results
from app.parser import enrich_detail, enrich_source_links, ensure_paper_id, extract_row, log_missing
from app.checkpoint import resume_checkpoint, save_checkpoint
from app.journal_metrics import JournalCache, enrich_journal
from app.review import filter_reasons, qualify
from app.native_filters import confirm_native_filters, filter_configuration, select_journal_database, set_journal_years, set_native_filters, verify_native_filters
from app.scoring import score_paper
from app.search_debug import SearchUI, pause_debug
from app.source_filter import SOURCE_FILTER_ERROR, apply_academic_filter, require_academic_results
from app.utils import AgentError, NavigationError, SelectorError, browser_error_message, create_task, safe_url, setup_logging, write_private_json


def wait_results(page, guard, timeout_ms, previous=None, ui=None):
    ui = ui or SearchUI(page, guard, timeout_ms)
    ui.track("Search results", S.result_candidates(page))
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        guard.check(page)
        table = ui.probe()
        if table is not None and table.locator(S.TABLE_ROWS).count():
            if previous is None or table.locator(S.TABLE_ROWS).first.inner_text() != previous:
                return table
        empty = page.get_by_text(re.compile(S.NO_RESULTS_TEXT)).first
        if empty.is_visible():
            return None
        page.wait_for_timeout(200)
    raise SelectorError(f"Results unavailable/unchanged; selector={S.RESULT_TABLE}; page={safe_url(page.url)}; timeout={timeout_ms}ms")


def execute_search(page, query, settings, guard, ui=None):
    ui = ui or SearchUI(page, guard, settings.timeout_ms)
    form = ui.css("Advanced Search form", S.ADVANCED_FORM)
    ui.find("Reset search", [
        (f'role=link[name="{S.RESET_SEARCH}"]', form.get_by_role("link", name=S.RESET_SEARCH, exact=True)),
        (f'text="{S.RESET_SEARCH}"', form.get_by_text(S.RESET_SEARCH, exact=True)),
    ]).click()
    select_journal_database(ui)
    form = ui.css("Journal Advanced Search form", S.ADVANCED_FORM)
    set_native_filters(ui, query)
    row = ui.css("First visible search row", S.SUBJECT_ROWS, form)
    subject = ui.css("First-row subject field", S.ROW_FIELD, row)
    if subject.inner_text().strip() != "主题":
        raise SelectorError("The first advanced-search field is not Subject (主题).")
    ui.find("First-row subject input", S.input_candidates(row)).fill(query.expression)
    for label in (S.LANGUAGE_EXPANSION, S.SYNONYM_EXPANSION):
        ui.find(f"Expansion: {label}", [(f'label="{label}"', form.get_by_label(label, exact=True))]).uncheck()
    if page.locator(S.JOURNAL_YEAR_START).is_visible():
        set_journal_years(ui, query)
    else:
        set_date_range(ui, query)
    guard.delay(page, settings.request_delay_seconds)
    ui.find("Search button", S.button_candidates(form)).click()
    return wait_results(page, guard, settings.timeout_ms, ui=ui)


def read_candidate_detail(context, guard, page, paper, query, settings, ui, logger):
    guard.delay(page, settings.request_delay_seconds)
    detail = context.new_page()
    ui.page = detail
    try:
        ui.track("Open article detail", [])
        navigate(detail, paper.detail_url, guard, logger)
        guard.delay(detail, settings.request_delay_seconds)
        ui.track("Optional detail fields", [(selector, detail.locator(selector)) for selector in (S.DETAIL_ABSTRACT, S.DETAIL_KEYWORDS, S.DETAIL_AUTHORS, S.DETAIL_SOURCE, S.DETAIL_LABEL_ROWS, S.DETAIL_METADATA)])
        enrich_detail(detail, paper)
        enrich_source_links(detail, paper)
        guard.check(detail)
    except (PlaywrightError, NavigationError) as exc:
        guard.check(detail)
        logger.warning("Detail fields unavailable for candidate %s: %s", paper.title, browser_error_message(exc))
    finally:
        detail.close()
        ui.page = page
    if ui.date_filter_status != "skipped" and paper.year is not None and not query.year_start <= paper.year <= query.year_end:
        raise AgentError("The detail page reports an out-of-range year. This row was excluded; verify the CNKI date filter.")


def screen_candidate(context, guard, page, paper, query, settings, ui, cache, logger):
    score_paper(paper, query)
    print(f"relevance (initial) = {paper.relevance_score}")
    details_read = False
    # Low title-only scores are not conclusive: an abstract may rescue relevance.
    if paper.relevance_score < query.filters.min_relevance_score:
        read_candidate_detail(context, guard, page, paper, query, settings, ui, logger)
        details_read = True
        score_paper(paper, query)
        paper.relevance_evidence_incomplete = not bool(paper.abstract)
        if paper.relevance_score < query.filters.min_relevance_score:
            qualify(paper, query.filters, query)
            logger.info("Journal lookup skipped after relevance screening: %s", paper.rejection_reason)
            print(f"relevance = {paper.relevance_score}; {paper.filter_status}: {paper.rejection_reason}")
            return
    # Known year/citation/classification failures also need no further visits.
    if filter_reasons(paper, query.filters, query)[0]:
        qualify(paper, query.filters, query)
        return
    enrich_journal(context, guard, paper, cache, settings, logger)
    score_paper(paper, query)
    print(f"Journal: {paper.journal or 'NA'}\nComposite IF = {paper.composite_impact_factor if paper.composite_impact_factor is not None else 'NA'}")
    threshold = query.filters.min_composite_impact_factor
    if threshold is not None and (paper.composite_impact_factor is None or paper.composite_impact_factor < threshold):
        qualify(paper, query.filters, query)
        message = "UNCERTAIN: composite IF unavailable" if paper.composite_impact_factor is None else f"FAIL: composite IF below {threshold:g}"
        logger.info("%s", message)
        print(message)
        return
    # A locally required category can be decided by the matched journal cache.
    if filter_reasons(paper, query.filters, query)[0]:
        qualify(paper, query.filters, query)
        return
    identity = (paper.journal, paper.issn, paper.cn_number, paper.year)
    if not details_read:
        read_candidate_detail(context, guard, page, paper, query, settings, ui, logger)
    if identity != (paper.journal, paper.issn, paper.cn_number, paper.year):
        # Details may correct the source/year. Reuse the cache and revalidate metrics.
        for field in ("composite_impact_factor", "comprehensive_impact_factor", "impact_factor_year", "impact_factor_type", "impact_factor_source", "is_cssci", "is_cssci_extended", "is_pkucore", "is_cscd", "journal_level", "classification_evidence"):
            setattr(paper, field, None)
        enrich_journal(context, guard, paper, cache, settings, logger)
    score_paper(paper, query)
    qualify(paper, query.filters, query)
    print(f"relevance = {paper.relevance_score}\n{'PASS' if paper.selected else paper.filter_status.upper() + ': ' + (paper.rejection_reason or 'NA')}")


def run_search(query, settings, task=None):
    resuming = task is not None
    task = task if resuming else create_task(query)
    logger = setup_logging(task)
    logger.info("Research topic=%s user_keywords=%s generated_keywords=%s mode=%s years=%s-%s expression=%s readable=%s dry_run=%s target_qualified_results=%s filters=%s", query.research_topic, query.user_keywords, query.generated_keywords, query.keyword_mode, query.year_start, query.year_end, query.expression, query.readable_expression, query.dry_run, query.target_qualified_results, query.filters.model_dump())
    logger.info("Filter configuration: %s", filter_configuration(query))
    print(f"Task directory: {task}")
    papers, completed_ids = resume_checkpoint(task) if resuming else ([], set())
    if any(p.source_type != "academic_journals_only" for p in papers):
        raise AgentError("This checkpoint predates confirmed academic-journal filtering. Start a new search; the old task remains available for review.")
    for paper in papers:
        qualify(paper, query.filters, query)
    cache = JournalCache()
    qualified = lambda: [p for p in papers if p.paper_id in completed_ids and p.filter_status == "qualified"]
    if resuming:
        print(f"Resume: {len(completed_ids)} candidates checked; {len(qualified())} qualified.")
    completed = False
    stop_reason = "error"
    previous_status = json.loads((task / "status.json").read_text()) if resuming and (task / "status.json").is_file() else {}
    source_status = previous_status.get("academic_journal_filter", "not_attempted")
    ui = None

    def status_payload(status):
        return {"status": status, "records": len(qualified()), "candidates_checked": len(completed_ids),
                "qualified_count": len(qualified()), "target_qualified_results": query.target_qualified_results,
                "target_reached": len(qualified()) >= query.target_qualified_results,
                "date_filter_status": ui.date_filter_status if ui else previous_status.get("date_filter_status", "not_attempted"),
                "source_type": query.source_type, "academic_journal_filter": source_status, "stop_reason": stop_reason,
                "cnki_native_filter_status": ui.native_filter_status if ui else previous_status.get("cnki_native_filter_status", "not_attempted"),
                "cnki_native_filters_applied": ui.native_filters if ui else previous_status.get("cnki_native_filters_applied", {})}

    try:
        if len(qualified()) >= query.limit:
            completed, stop_reason = True, "target_reached" if len(qualified()) >= query.target_qualified_results else "dry_run_limit"
        elif query.candidate_limit is not None and len(completed_ids) >= query.candidate_limit:
            completed, stop_reason = True, "dry_run_limit"
        else:
            source_status = "not_attempted"
            with browser_session(settings, logger) as (context, guard):
                page = context.new_page()
                ui = SearchUI(page, guard, settings.timeout_ms)
                try:
                    navigate(page, search_entry(settings), guard, logger)
                    execute_search(page, query, settings, guard, ui)
                    source_status = "failed"
                    table = apply_academic_filter(page, guard, settings, ui, logger)
                    source_status = "applied"
                    confirm_native_filters(ui, query)
                    count_text = page.locator(S.RESULT_COUNT).inner_text()
                    found = re.search(r"共找到\s*([\d,]+)\s*条", count_text)
                    print(f"Candidates found: {found.group(1) if found else 'NA'}")
                    seen = set(completed_ids)
                    page_number = 1
                    page_signatures = set()
                    stop_reason = "results_exhausted"
                    while table is not None:
                        require_academic_results(page, table)
                        verify_native_filters(ui, ui.native_filters, expand=True)
                        logger.info("Result page %s at %s", page_number, safe_url(page.url))
                        ui.track("Result headers", [(S.TABLE_HEADERS, table.locator(S.TABLE_HEADERS))])
                        headers = table.locator(S.TABLE_HEADERS).all_inner_texts()
                        if not any(re.sub(r"\s+", "", header) in S.HEADER_FIELDS["year"] for header in headers):
                            raise SelectorError(f"Publication-year column is unavailable; selector={S.TABLE_HEADERS}; page={safe_url(page.url)}")
                        rows = table.locator(S.TABLE_ROWS)
                        # Repeated pages must not become an unbounded pagination loop.
                        signature = tuple(rows.all_inner_texts())
                        if signature in page_signatures:
                            raise SelectorError("CNKI repeated a results page; stopped before reprocessing candidates.")
                        page_signatures.add(signature)
                        for index in range(rows.count()):
                            if len(qualified()) >= query.limit or (query.candidate_limit is not None and len(completed_ids) >= query.candidate_limit):
                                break
                            guard.check(page)
                            require_academic_results(page, table)
                            verify_native_filters(ui, ui.native_filters, expand=True)
                            row = rows.nth(index)
                            link = ui.find(f"Result {index + 1} title", S.title_candidates(row))
                            paper = extract_row(row, headers, query, page.url, link)
                            ensure_paper_id(paper)
                            if paper.paper_id in seen:
                                continue
                            seen.add(paper.paper_id)
                            paper.source_type = query.source_type
                            for key, enabled in ui.native_filters.items():
                                setattr(paper, f"cnki_{key}_filter_applied", enabled)
                            paper.cnki_native_filter_evidence = "CNKI 学术期刊; submitted source checkboxes verified: " + ", ".join(key for key, enabled in ui.native_filters.items() if enabled)
                            # Retain the accepted date-filter guard.
                            if ui.date_filter_status != "skipped" and paper.year is not None and not query.year_start <= paper.year <= query.year_end:
                                raise AgentError("CNKI returned an out-of-range year. Stopped to avoid exporting results with an unapplied date filter.")
                            papers.append(paper)
                            save_checkpoint(task, papers, completed_ids)
                            print(f"Checking candidate {len(completed_ids) + 1}...")
                            screen_candidate(context, guard, page, paper, query, settings, ui, cache, logger)
                            completed_ids.add(paper.paper_id)
                            save_checkpoint(task, papers, completed_ids)
                            export_audit(papers, task)
                            log_missing(paper, logger, len(papers))
                            logger.info("Checked %s; qualified %s / %s; filter_status=%s; reason=%s", len(completed_ids), len(qualified()), query.limit, paper.filter_status, paper.rejection_reason or "NA")
                            print(f"Checked: {len(completed_ids)} | Qualified: {len(qualified())}/{query.limit} | {paper.filter_status} | {paper.title}")
                        if len(qualified()) >= query.limit:
                            stop_reason = "target_reached" if len(qualified()) >= query.target_qualified_results else "dry_run_limit"
                            break
                        if query.dry_run:
                            stop_reason = "dry_run_limit"
                            break
                        next_page = page.get_by_text(S.NEXT_PAGE_TEXT, exact=True).first
                        if not next_page.is_visible() or not next_page.is_enabled():
                            break
                        if next_page.get_attribute("aria-disabled") == "true" or "disabled" in (next_page.get_attribute("class") or "").split():
                            break
                        previous = rows.first.inner_text()
                        guard.delay(page, settings.request_delay_seconds)
                        ui.track("Next result page", [(f'text="{S.NEXT_PAGE_TEXT}"', next_page)])
                        next_page.click()
                        table = wait_results(page, guard, settings.timeout_ms, previous, ui)
                        page_number += 1
                    completed = True
                except (PlaywrightError, SelectorError, NavigationError) as exc:
                    # Pause before the context manager closes the browser.
                    stop_reason = "error"
                    if "native source filters" in str(exc) or "source categories" in str(exc):
                        ui.native_filter_status = "failed"
                    if str(exc) == SOURCE_FILTER_ERROR:
                        source_status = "failed"
                        ui.track("Academic journal source filter", S.academic_candidates(page) + [
                            (S.ACTIVE_SOURCE_TABS, page.locator(S.ACTIVE_SOURCE_TABS)),
                            (S.TABLE_HEADERS, page.locator(S.RESULT_TABLE).locator(S.TABLE_HEADERS)),
                        ])
                        print(SOURCE_FILTER_ERROR)
                    write_private_json(task / "status.json", status_payload("failed"))
                    print(f"status = failed\nrecords = {len(qualified())}")
                    failed_stage = ui.stage
                    pause_debug(ui, logger, exc)
                    raise SelectorError(f"Search failed at {failed_stage}: {exc if isinstance(exc, SelectorError) else browser_error_message(exc)}. See debug/ and the task search.log.") from None
    finally:
        if not completed:
            stop_reason = "error"
        for paper in papers:
            if paper.paper_id not in completed_ids:
                paper.filter_status, paper.review_status, paper.selected = "uncertain", "manual_review", False
                paper.metadata_issues = ";".join(filter(None, [paper.metadata_issues, "搜索中断，记录待完成"]))
                paper.rejection_reason = paper.metadata_issues
        save_checkpoint(task, papers, completed_ids)
        export_audit(papers, task)
        status = "failed" if not completed else "completed" if len(qualified()) >= query.target_qualified_results else "incomplete" if qualified() else "no_qualified_results"
        payload = status_payload(status)
        write_private_json(task / "status.json", payload)
        logger.info("Search status: %s", payload)
        print(f"\nstatus = {status}\nrecords = {len(qualified())}\ncandidates_checked = {len(completed_ids)}\nstop_reason = {stop_reason}\ndate_filter_status = {payload['date_filter_status']}")
        if papers:
            csv_path, excel_path = export_results(qualified(), task)
            report = export_filter_report(papers, cache, task)
            from app.selection import ensure_selection
            ensure_selection(task, papers=qualified())
            print(f"Qualified papers exported: {len(qualified())}\nCSV: {csv_path}\nExcel: {excel_path}\nAudit: {task / 'audit'}\nFilter report: {report}")
        else:
            print("No main CSV/XLSX created because no academic-journal candidates were collected.")
    return task
