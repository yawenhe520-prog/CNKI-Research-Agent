"""Search locator diagnostics and a manual pause before browser teardown."""
import os
import time
from html import escape
from html.parser import HTMLParser
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError

from app.browser import login_url_diagnostic
from app.utils import AgentError, ROOT, SelectorError, browser_error_message


class SearchUI:
    def __init__(self, page, guard, timeout_ms):
        self.page, self.guard, self.timeout_ms = page, guard, timeout_ms
        self.stage = "Open Advanced Search"
        self.candidates = []
        self.selected = None
        self.attempts = {}
        self.date_filter_status = "not_attempted"
        self.native_filters = {"cssci": False, "pkucore": False, "cscd": False}
        self.native_filter_status = "not_attempted"

    def track(self, stage, candidates):
        self.stage, self.candidates, self.selected = stage, candidates, None

    def probe(self):
        observations, selected = [], None
        for name, locator in self.candidates:
            visible = [node.is_visible() for node in locator.all()]
            observations.append((name, len(visible), visible))
            if selected is None and any(visible):
                index = visible.index(True)
                selected = locator.nth(index)
                self.selected = f"{name} >> nth={index}"
        self.attempts[(self.stage, tuple(name for name, _ in self.candidates))] = observations
        return selected

    def find(self, stage, candidates):
        self.track(stage, candidates)
        deadline = time.monotonic() + self.timeout_ms / 1000
        while time.monotonic() < deadline:
            self.guard.check(self.page)
            selected = self.probe()
            if selected is not None:
                return selected
            self.page.wait_for_timeout(200)
        raise SelectorError(f"{stage}: no visible candidate after {self.timeout_ms}ms")

    def css(self, stage, selector, scope=None):
        return self.find(stage, [(selector, (scope if scope is not None else self.page).locator(selector))])


class DebugHTML(HTMLParser):
    """Keep inspectable DOM structure, excluding executable/private payloads."""
    OMIT = {"script", "style", "noscript", "textarea"}
    ATTRIBUTES = {
        "id", "class", "type", "name", "role", "title", "placeholder", "for",
        "style", "colspan", "rowspan", "hidden", "disabled", "readonly", "checked",
        "data-tipid", "data-value", "data-val", "data-year", "data-month", "data-date",
    }

    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url, self.parts, self.omitted = url, [], []

    def handle_starttag(self, tag, attrs):
        if tag in self.OMIT:
            self.omitted.append(tag)
        if self.omitted or tag == "meta":
            return
        attributes = []
        for key, value in attrs:
            if key in {"href", "src"}:
                value = login_url_diagnostic(urljoin(self.url, value or ""))
            elif key == "value":
                value = value if dict(attrs).get("type") in {"button", "submit", "reset"} else "[redacted]"
            elif key not in self.ATTRIBUTES and not key.startswith("aria-"):
                continue
            if key == "style" and "url(" in (value or "").lower():
                continue
            attributes.append(f' {key}="{escape(value or "", quote=True)}"')
        self.parts.append(f"<{tag}{''.join(attributes)}>")

    def handle_endtag(self, tag):
        if self.omitted:
            if tag == self.omitted[-1]:
                self.omitted.pop()
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.omitted:
            self.parts.append(escape(data))


def private_file(path, content):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content if isinstance(content, bytes) else content.encode("utf-8"))


def pause_debug(ui, logger, exc, *, directory=None, read_input=None):
    page = ui.page
    directory = directory or ROOT / "debug"
    read_input = read_input or input

    def report(message):
        logger.error("%s", message)
        print(message)

    reason = str(exc) if isinstance(exc, AgentError) else browser_error_message(exc)
    report(f"Search interaction failed: {reason}; stage={ui.stage}; selector={ui.selected or 'no visible candidate'}")
    if page.is_closed():
        report("The browser page was already closed externally; no live snapshot is available.")
        return
    report(f"Current URL (private values redacted): {login_url_diagnostic(page.url)}")
    try:
        report(f"Current page title: {page.title()}")
        for (stage, _), observations in ui.attempts.items():
            for name, count, visible in observations:
                report(f"Attempted [{stage}]: {name}; count={count}; visible={visible}")
        for name, locator in ui.candidates:
            visible = [node.is_visible() for node in locator.all()]
            report(f"Current candidate: {name}; count={len(visible)}; visible={visible}")
    except PlaywrightError as diagnostic_error:
        report(f"Locator diagnostics unavailable: {browser_error_message(diagnostic_error)}")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        private_file(directory / "current_url.txt", login_url_diagnostic(page.url) + "\n")
        document = DebugHTML(page.url)
        document.feed(page.content())
        private_file(directory / "page.html", "".join(document.parts))
    except (OSError, PlaywrightError) as snapshot_error:
        report(f"HTML/URL snapshot unavailable: {browser_error_message(snapshot_error)}")
    try:
        mask = page.locator('input:not([type="button"]):not([type="submit"]):not([type="checkbox"]):not([type="radio"]), textarea, [contenteditable="true"]')
        private_file(directory / "timeout.png", page.screenshot(full_page=True, mask=[mask], timeout=5000))
    except (OSError, PlaywrightError) as snapshot_error:
        report(f"Screenshot unavailable: {browser_error_message(snapshot_error)}")
    report(f"Debug directory: {directory} (private; HTML payloads and input values redacted)")
    report("DEBUG PAUSED \u2014 inspect CNKI page")
    try:
        page.bring_to_front()
        while not page.is_closed():
            try:
                if read_input("Browser stays open for inspection. Type q to end this failed run: ").strip().lower() == "q":
                    return
            except EOFError:
                report("Terminal input closed; keeping the browser open. Close its window or press Ctrl+C to end.")
                while not page.is_closed():
                    page.wait_for_timeout(250)
                return
    except PlaywrightError:
        # Closing the browser manually is also an explicit end to the debug pause.
        return
