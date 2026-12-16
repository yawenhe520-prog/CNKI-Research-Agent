"""Bounded CNKI date entry, with an explicit unfiltered-search fallback."""
import logging
import re
import time

from playwright.sync_api import Error as PlaywrightError

from app import selectors as S
from app.utils import SelectorError


DATE_VALUE_JS = """(element, value) => {
    if (!(element instanceof HTMLInputElement) || element.disabled ||
        !['text', 'date'].includes(element.type)) return false;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(element, value);
    return true;
}"""


def report(message):
    logging.getLogger("cnki_agent").info("%s", message)
    print(message)


def failure_reason(exc):
    if isinstance(exc, SelectorError):
        return str(exc)
    # Raw Playwright call logs can contain URLs, tokens and DOM attributes.
    # Retain actionable failure reasons without copying those payloads.
    text = str(exc).lower()
    reasons = [reason for reason in (
        "intercepts pointer events", "not stable", "not attached", "detached",
        "not visible", "not enabled", "not editable", "read-only", "readonly",
        "outside of the viewport", "strict mode violation", "has been closed",
    ) if reason in text]
    timeout = re.search(r"timeout\s+\d+ms exceeded", text)
    if timeout:
        reasons.append(timeout.group())
    return f"{type(exc).__name__}: " + ("; ".join(reasons) or "operation failed; see the date control state above")


def date_control(ui, stage, selector):
    # Resolve a new locator for every action; never retain ElementHandles.
    locator = ui.page.locator(selector).first
    ui.track(stage, [(selector, ui.page.locator(selector))])
    ui.probe()
    return locator


def click_date(ui, stage, selector):
    ui.guard.check(ui.page)
    control = date_control(ui, stage, selector)
    attached = control.count() > 0
    visible = attached and control.is_visible()
    enabled = attached and control.is_enabled()
    bounds = control.bounding_box(timeout=1000) if attached else None
    report(f"{stage}; selector={selector}; attached={attached}; visible={visible}; enabled={enabled}; bounding_box={bounds}")
    if not (attached and visible and enabled and bounds):
        raise SelectorError(f"{stage}: date control is not actionable; selector={selector}")
    try:
        control.click(timeout=min(ui.timeout_ms, 3000))
    except PlaywrightError as exc:
        report(f"{stage} click failed; selector={selector}; reason={failure_reason(exc)}")
        raise


def enter_date(ui, selector, value, *, use_fill):
    ui.guard.check(ui.page)
    control = date_control(ui, "Direct date entry", selector)
    control.wait_for(state="attached", timeout=min(ui.timeout_ms, 3000))
    if not control.is_visible():
        raise SelectorError(f"Date input is not visible; selector={selector}")
    supports_value = control.evaluate("e => e instanceof HTMLInputElement && !e.disabled && ['text', 'date'].includes(e.type)")
    if not supports_value:
        raise SelectorError(f"Date input does not support a date string; selector={selector}")
    editable = control.is_editable()
    for method in (("fill", "DOM value") if use_fill and editable else ("DOM value",)):
        ui.guard.check(ui.page)
        report(f"Date entry; selector={selector}; editable={editable}; method={method}")
        try:
            control = date_control(ui, "Direct date entry", selector)
            if method == "fill":
                control.fill(value, timeout=min(ui.timeout_ms, 3000))
            elif not control.evaluate(DATE_VALUE_JS, value):
                raise SelectorError(f"Date input rejected DOM value; selector={selector}")
            for event in ("input", "change", "blur"):
                # Re-resolve after each event in case the component replaces the input.
                ui.page.locator(selector).first.dispatch_event(event, timeout=min(ui.timeout_ms, 3000))
            ui.page.wait_for_timeout(200)
            if ui.page.locator(selector).first.input_value(timeout=1000) != value:
                raise SelectorError(f"Date value did not persist after input/change/blur; selector={selector}")
            return
        except (PlaywrightError, SelectorError) as exc:
            if method != "fill":
                raise
            report(f"Date fill failed; selector={selector}; reason={failure_reason(exc)}; trying DOM value once")


def select_calendar_option(ui, heading, menu_selector, option_selector):
    page = ui.page
    click_date(ui, "Open calendar menu", f"{S.CALENDAR} {heading}")
    deadline = time.monotonic() + min(ui.timeout_ms, 5000) / 1000
    for _ in range(25):
        if time.monotonic() >= deadline:
            break
        ui.guard.check(page)
        menu = date_control(ui, "Calendar menu", f"{S.CALENDAR} {menu_selector}")
        option = date_control(ui, "Calendar option", f"{S.CALENDAR} {option_selector}")
        bounds, target = menu.bounding_box(timeout=1000), option.bounding_box(timeout=1000)
        if bounds and target:
            if bounds["y"] + 1 <= target["y"] and target["y"] + target["height"] <= bounds["y"] + bounds["height"] - 1:
                click_date(ui, "Calendar option", f"{S.CALENDAR} {option_selector}")
                return
            menu.hover(timeout=1000)
            page.mouse.wheel(0, -120 if target["y"] < bounds["y"] else 120)
        page.wait_for_timeout(100)
    raise SelectorError(f"Calendar option remains clipped after bounded scrolling; selector={option_selector}")


def set_picker_date(ui, selector, year, month, day):
    click_date(ui, "Date input", selector)
    ui.page.locator(S.CALENDAR).first.wait_for(state="visible", timeout=min(ui.timeout_ms, 3000))
    for heading, menu, option in (
        (S.CALENDAR_YEAR, S.CALENDAR_YEAR_MENU, S.CALENDAR_YEAR_OPTION.format(year=year)),
        (S.CALENDAR_MONTH, S.CALENDAR_MONTH_MENU, S.CALENDAR_MONTH_OPTION.format(month=month - 1)),
    ):
        select_calendar_option(ui, heading, menu, option)
    selector_day = f"{S.CALENDAR} {S.CALENDAR_DAY.format(year=year, month=month - 1, day=day)}"
    click_date(ui, "Calendar day", selector_day)
    if ui.page.locator(selector).first.input_value(timeout=1000) != f"{year:04d}-{month:02d}-{day:02d}":
        raise SelectorError(f"Date picker did not apply the requested date; selector={selector}")


def verify_range(ui, values):
    # Clicking the observed range label dismisses the picker without resetting
    # the subject or other working search controls.
    ui.guard.check(ui.page)
    if ui.page.locator(S.CALENDAR).first.is_visible():
        ui.page.get_by_text(S.DATE_RANGE_LABEL, exact=True).click(timeout=min(ui.timeout_ms, 3000))
    ui.page.wait_for_timeout(200)
    for selector, expected in values:
        if ui.page.locator(selector).first.input_value(timeout=1000) != expected:
            raise SelectorError(f"Date range verification failed; selector={selector}")


def set_date_range(ui, query):
    values = [(S.DATE_START, f"{query.year_start:04d}-01-01"), (S.DATE_END, f"{query.year_end:04d}-12-31")]
    ui.date_filter_status = "failed"
    for method in ("direct", "picker"):
        try:
            if method == "direct":
                for selector, value in values:
                    enter_date(ui, selector, value, use_fill=True)
            else:
                set_picker_date(ui, S.DATE_START, query.year_start, 1, 1)
                set_picker_date(ui, S.DATE_END, query.year_end, 12, 31)
            verify_range(ui, values)
            ui.date_filter_status = "applied"
            report(f"date_filter_status = applied; method={method}; range={values[0][1]} to {values[1][1]}")
            return
        except (PlaywrightError, SelectorError) as exc:
            report(f"Date range method={method} failed; stage={ui.stage}; reason={failure_reason(exc)}")
            # Authentication/challenge pauses and user cancellation must not be
            # mistaken for an optional date-control failure.
            ui.guard.check(ui.page)
    # A partial range must never survive an unfiltered fallback.
    for selector, _ in values:
        enter_date(ui, selector, "", use_fill=False)
    verify_range(ui, [(selector, "") for selector, _ in values])
    ui.date_filter_status = "skipped"
    report("date_filter_status = skipped; both date fields cleared; continuing subject search without a year filter")
