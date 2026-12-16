"""Observed CNKI journal controls; one native category avoids their OR semantics."""
import logging

from playwright.sync_api import Error as PlaywrightError

from app import selectors as S
from app.dates import enter_date
from app.source_filter import academic_active
from app.utils import SelectorError

CATEGORIES = {"cssci": ("CSSCI", "CSI"), "pkucore": ("北大核心", "HX"), "cscd": ("CSCD", "CSD")}


def native_plan(filters):
    requested = {"cssci": filters.cssci_only and not filters.cssci_extended_accepted,
                 "pkucore": filters.pkucore_only, "cscd": filters.cscd_only}
    primary = next((key for key, enabled in requested.items() if enabled), None)
    return {key: key == primary for key in CATEGORIES}


def filter_configuration(query):
    plan = native_plan(query.filters)
    local = {"min_composite_impact_factor": query.filters.min_composite_impact_factor,
             "min_relevance_score": query.filters.min_relevance_score,
             "min_citation_count": query.filters.min_citation_count,
             "cssci_only": query.filters.cssci_only and not plan["cssci"],
             "pkucore_only": query.filters.pkucore_only and not plan["pkucore"],
             "cscd_only": query.filters.cscd_only and not plan["cscd"],
             "cssci_extended_accepted": query.filters.cssci_extended_accepted}
    return {"database": {"academic_journals_only": True}, "cnki_native_filters": plan, "local_filters": local}


def report(message):
    logging.getLogger("cnki_agent").info("%s", message)
    print(message)


def source_label(ui, label):
    return ui.page.locator("#ModuleSearch").get_by_label(label, exact=True)


def select_journal_database(ui):
    if not academic_active(ui.page):
        ui.find("Academic journal database", S.academic_candidates(ui.page)).click()
    ui.find("Active academic journal database", [(S.ACTIVE_ACADEMIC_TAB, ui.page.locator(S.ACTIVE_ACADEMIC_TAB))])
    if not academic_active(ui.page):
        raise SelectorError("Academic journal source filter could not be confirmed.")
    # The database switch renders a different form. Wait for its category controls.
    ui.find("Journal source categories", [("label=全部期刊", source_label(ui, "全部期刊"))])


def category_controls(ui):
    return ui.page.locator(S.NATIVE_CATEGORIES)


def verify_native_filters(ui, plan, *, expand=False):
    if expand and not source_label(ui, "全部期刊").is_visible():
        ui.find("Expand submitted journal conditions", [(S.EXPAND_SEARCH, ui.page.locator(S.EXPAND_SEARCH))]).click()
    ui.find("Submitted journal source categories", [("label=全部期刊", source_label(ui, "全部期刊"))])
    controls = category_controls(ui)
    checked = {node.get_attribute("key") for node in controls.all() if node.is_visible() and node.is_checked()}
    expected = {CATEGORIES[key][1] for key, enabled in plan.items() if enabled}
    all_checked = source_label(ui, "全部期刊").is_checked()
    news = source_label(ui, "包含资讯")
    news_checked = news.is_checked()
    if checked != expected or all_checked != (not expected) or not academic_active(ui.page) or news_checked:
        ui.native_filter_status = "failed"
        raise SelectorError(f"CNKI native source filters could not be confirmed; expected={sorted(expected)}, checked={sorted(checked)}, all_journals={all_checked}, include_news={news_checked}. No candidates will be accepted.")


def set_native_filters(ui, query):
    plan = native_plan(query.filters)
    ui.native_filters = {key: False for key in CATEGORIES}
    ui.native_filter_status = "failed"
    # Clear all category choices, including categories not exposed by this CLI.
    for node in category_controls(ui).all():
        if node.is_visible():
            node.uncheck()
    ui.find("Exclude journal news", [("label=包含资讯", source_label(ui, "包含资讯"))]).uncheck()
    if not any(plan.values()):
        source_label(ui, "全部期刊").check()
    for key, enabled in plan.items():
        if enabled:
            label, code = CATEGORIES[key]
            ui.find(f"Native {label} checkbox", [(f'label={label}', source_label(ui, label)),
                    (f'input[key="{code}"]', ui.page.locator(f'{S.NATIVE_CATEGORIES}[key="{code}"]'))]).check()
    verify_native_filters(ui, plan)
    ui.native_filter_status = "configured"
    config = filter_configuration(query)
    report(f"Filter plan: {config}")
    remaining = [label for key, (label, _) in CATEGORIES.items() if config["local_filters"][key + "_only"]]
    if remaining:
        report("CNKI source checkboxes broaden results (OR behavior observed). One native category is used; local AND verification required for: " + ", ".join(remaining))
    return plan


def confirm_native_filters(ui, query):
    plan = native_plan(query.filters)
    ui.native_filter_status = "failed"
    verify_native_filters(ui, plan, expand=True)
    ui.native_filters = plan
    ui.native_filter_status = "applied"
    report("CNKI database: 学术期刊")
    for key, (label, _) in CATEGORIES.items():
        if plan[key]:
            report(f"CNKI {label} filter: applied")
        display = "PKU Core" if key == "pkucore" else label
        report(f"{display} filter: {'ON' if plan[key] else 'OFF'}")
    return plan


def set_journal_years(ui, query):
    """Adapt the journal form's 4-digit year controls without changing dates.py."""
    values = [(S.JOURNAL_YEAR_START, str(query.year_start)), (S.JOURNAL_YEAR_END, str(query.year_end))]
    ui.date_filter_status = "failed"
    try:
        for selector, value in values:
            enter_date(ui, selector, value, use_fill=True)
            ui.page.locator(selector).dispatch_event("keyup")
        if any(ui.page.locator(selector).input_value() != value for selector, value in values):
            raise SelectorError("Publication years did not persist.")
        ui.date_filter_status = "applied"
    except (PlaywrightError, SelectorError):
        ui.guard.check(ui.page)
        for selector, _ in values:
            enter_date(ui, selector, "", use_fill=True)
        if any(ui.page.locator(selector).input_value() for selector, _ in values):
            raise SelectorError("Publication years could not be cleared safely.") from None
        ui.date_filter_status = "skipped"
    report(f"date_filter_status = {ui.date_filter_status}")
