"""Require CNKI's academic-journal tab and refreshed journal results."""
import re
import time

from playwright.sync_api import Error as PlaywrightError

from app import selectors as S
from app.utils import SelectorError

SOURCE_FILTER_ERROR = "Academic journal source filter could not be confirmed."


def academic_active(page):
    active = [tab for tab in page.locator(S.ACTIVE_SOURCE_TABS).all() if tab.is_visible()]
    return len(active) == 1 and active[0].get_attribute("resource") == "JOURNAL"


def journal_table_ready(table):
    headers = [re.sub(r"\s+", "", text) for text in table.locator(S.TABLE_HEADERS).all_inner_texts()]
    return S.ACADEMIC_HEADER in headers and "数据库" not in headers


def require_academic_results(page, table):
    if not academic_active(page) or (table is not None and not journal_table_ready(table)):
        raise SelectorError(SOURCE_FILTER_ERROR)


def apply_academic_filter(page, guard, settings, ui, logger):
    try:
        ui.find("Academic journal source filter", S.academic_candidates(page))
        if not academic_active(page):
            guard.delay(page, settings.request_delay_seconds)
            ui.find("Academic journal source filter", S.academic_candidates(page)).click()
        deadline = time.monotonic() + settings.timeout_ms / 1000
        while time.monotonic() < deadline:
            guard.check(page)
            table = page.locator(S.RESULT_TABLE)
            if academic_active(page):
                if table.is_visible() and journal_table_ready(table) and table.locator(S.TABLE_ROWS).count():
                    break
                count = page.locator(S.RESULT_COUNT)
                tab = page.locator(S.ACTIVE_ACADEMIC_TAB)
                # Both independent displayed counts must say zero, not a stale mixed result.
                if count.is_visible() and re.search(r"共找到\s*0\s*条", count.inner_text()) and tab.locator("em").inner_text().strip() == "0":
                    table = None
                    break
            page.wait_for_timeout(200)
        else:
            raise SelectorError(SOURCE_FILTER_ERROR)
    except (PlaywrightError, SelectorError):
        logger.error(SOURCE_FILTER_ERROR)
        print(SOURCE_FILTER_ERROR)
        raise SelectorError(SOURCE_FILTER_ERROR) from None
    logger.info("CNKI source type: 学术期刊")
    logger.info("Database filter: 学术期刊")
    logger.info("Academic journal filter: applied")
    print("CNKI source type: 学术期刊\nAcademic journal filter: applied")
    print("Database filter: 学术期刊")
    return table
