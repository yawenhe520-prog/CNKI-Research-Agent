"""Sequential, visible-browser downloads through current article controls."""
import time
from contextlib import ExitStack
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from app import selectors as S
from app.browser import authentication_reason, has_visible, navigate
from app.download_diagnostics import log_download_failure, target_closed_error
from app.download_routes import DownloadRoute, ManualDownloadRequired, entry_details, followup_entry
from app.paper_files import normalized
from app.session import AuthenticationRecovered
from app.utils import AgentError, UserStopped, safe_url


class DownloadAccess:
    def __init__(self, context, guard, logger, on_pause, read_input=input):
        self.context, self.guard, self.logger = context, guard, logger
        self.on_pause, self.read_input = on_pause, read_input

    def reason(self, page):
        reason = self.guard.reason(page)
        if reason:
            return reason
        for phrase in S.DOWNLOAD_RESTRICTION_TEXT:
            if has_visible(page.get_by_text(phrase, exact=True)):
                return f"Download access restriction: {phrase}"
        return None

    def pause(self, page, reason):
        self.on_pause(reason)
        self.logger.warning("Manual action: %s; page=%s", reason, safe_url(page.url))
        page.bring_to_front()
        print(f"Paused: {reason}")
        answer = self.read_input("Handle this browser page manually, then Enter; q to stop: ")
        if answer.strip().lower() == "q":
            raise UserStopped("Stopped at a download access restriction. Progress saved.")
        self.guard.blocked = None

    def check(self, page):
        pages = [page] if not page.is_closed() else [tab for tab in self.context.pages if not tab.is_closed()]
        for current in pages:
            while reason := self.reason(current):
                if authentication_reason(reason):
                    self.on_pause(reason)
                    self.guard.recover_authentication(current, read_input=self.read_input)
                    raise AuthenticationRecovered("Institutional authentication restored; reopen the current paper.")
                self.pause(current, reason)

    def check_all(self):
        for page in list(self.context.pages):
            if not page.is_closed():
                self.check(page)

    def delay(self, page, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.check_all()
            page.wait_for_timeout(200)
        self.check_all()


def current_entry(page):
    for kind, label, selector in S.DOWNLOAD_ENTRIES:
        candidates = (page.get_by_role("link", name=label, exact=True), page.locator(selector))
        for locator in candidates:
            for entry in locator.all():
                if entry.is_visible():
                    if not entry.is_enabled() or entry.get_attribute("aria-disabled") == "true":
                        raise AgentError(f"{kind.upper()} download entry is disabled; inspect access manually.")
                    return kind, entry
    return None


class _DownloadReady(Exception):
    """Cancel the competing event wait once either page delivers a download."""


class _FollowPage(Exception):
    def __init__(self, page, entry):
        self.page, self.entry = page, entry


class DownloadBrowser:
    def __init__(self, context, access, settings, logger):
        self.context, self.access, self.settings, self.logger = context, access, settings, logger
        self.context_closed = False
        self.paper_pages, self.popups, self.download_events = [], [], []
        self.page, self.stage = None, "idle"
        self.paper_index = None
        context.on("close", self._context_did_close)

    def _context_did_close(self, *args):
        self.context_closed = True

    def connected(self):
        browser = self.context.browser
        return not self.context_closed and (browser is None or browser.is_connected())

    def log_failure(self, exc):
        log_download_failure(self.logger, exc, stage=self.stage, context=self.context, page=self.page,
                             context_closed=self.context_closed, popups=self.popups, download_events=self.download_events,
                             paper_index=self.paper_index)

    def close_paper(self):
        """Close only owned tabs, keeping a window for the persistent context."""
        try:
            if not self.connected() or not self.paper_pages:
                return
            if not any(not tab.is_closed() and tab not in self.paper_pages for tab in self.context.pages):
                self.context.new_page()  # Closing the last window can exit persistent Chrome.
            for tab in reversed(self.paper_pages):
                if not tab.is_closed():
                    try:
                        self.logger.info("Agent closing owned paper tab; index=%s; url=%s", self.paper_index, safe_url(tab.url))
                        tab.close()
                    except PlaywrightError as exc:
                        log_download_failure(self.logger, exc, stage="close paper tab", context=self.context, page=tab,
                                             context_closed=self.context_closed)
        except PlaywrightError as exc:
            if target_closed_error(exc):
                self.context_closed = True
            self.log_failure(exc)
        finally:
            self.paper_pages = []

    def open(self, paper):
        self.page, self.stage = None, "create detail page"
        self.popups, self.download_events = [], []
        if not paper.detail_url or urlsplit(paper.detail_url).scheme not in {"https", "http"}:
            raise AgentError("Missing or invalid saved detail_url.")
        if not self.connected():
            raise AgentError("Persistent browser context is closed; remaining papers are not attempted.")
        try:
            if not any(not tab.is_closed() for tab in self.context.pages):
                self.context.new_page()  # Keep a separate startup tab, even with an empty profile.
            page = self.context.new_page()
        except PlaywrightError as exc:
            if target_closed_error(exc):
                self.context_closed = True
            raise
        self.page = page
        lifecycle = self.context.__dict__.get("_cnki_lifecycle")
        if lifecycle:
            lifecycle.current_page = page
        self.paper_pages.append(page)
        self.stage = "open detail page"
        navigate(page, paper.detail_url, self.access, self.logger)
        self.access.delay(page, self.settings.request_delay_seconds)
        self.stage = "locate download entry"
        deadline = time.monotonic() + self.settings.timeout_ms / 1000
        while time.monotonic() < deadline:
            self.access.check_all()
            titles = page.locator(S.DETAIL_TITLE)
            visible_titles = [node.inner_text() for node in titles.all() if node.is_visible()]
            if visible_titles:
                if not any(normalized(title) == normalized(paper.title) for title in visible_titles):
                    raise AgentError("Detail title differs from the saved qualified paper; download stopped for this record.")
                try:
                    entry = current_entry(page)
                except AgentError as exc:
                    self.access.pause(page, str(exc))
                    continue
                if entry:
                    return page, entry[0]
            page.wait_for_timeout(200)
        raise AgentError("No confirmed article title and visible PDF/CAJ download entry before timeout.")

    def save(self, page, expected_kind, destination):
        self.page, self.stage = page, "locate download entry"
        self.access.check_all()
        entry = current_entry(page)
        if not entry or entry[0] != expected_kind:
            raise AgentError("Download entry changed; rerun to inspect the current entry.")
        href = entry_details(entry[1], self.logger)
        control, owner = entry[1], page
        href_used = False
        attempted = set()
        download = None
        with DownloadRoute(self, page) as route:
            # At most four page-provided actions, including one exact href visit.
            # The initial click remains the normal expect_download path.
            for attempt in range(4):
                attempted.add((owner, owner.url))
                try:
                    with ExitStack() as waits:
                        info = waits.enter_context(owner.expect_download(timeout=self.settings.timeout_ms))
                        if control is not None and control.get_attribute("target") == "_blank":
                            waits.enter_context(owner.expect_popup(timeout=self.settings.timeout_ms))
                        self.stage = "click download entry" if control is not None else "navigate page-provided href"
                        try:
                            if control is not None:
                                control.click(timeout=self.settings.timeout_ms)
                            else:
                                owner.goto(href, wait_until="domcontentloaded", timeout=self.settings.timeout_ms)
                        except PlaywrightError as exc:
                            if info.is_done():
                                try:
                                    download = info.value
                                except PlaywrightError:
                                    pass
                                else:
                                    if download not in route.downloads:
                                        self.download_events.append("detail page" if owner == page else "popup")
                                    raise _DownloadReady from None
                            # Navigation to a downloadable response can be aborted by
                            # Chromium after it has emitted the download event.
                            if not route.downloads and not target_closed_error(exc) and control is not None:
                                raise
                            self.log_failure(exc)
                        self.stage = "wait for download event or navigation"
                        deadline = time.monotonic() + self.settings.timeout_ms / 1000
                        expired_wait = False
                        while True:
                            route.discover()
                            if route.downloads:
                                download = route.downloads[0]
                                raise _DownloadReady
                            if not expired_wait and info.is_done():
                                try:
                                    download = info.value
                                except PlaywrightError as exc:
                                    if not target_closed_error(exc) and not isinstance(exc, PlaywrightTimeoutError):
                                        raise
                                    expired_wait = True
                                    self.log_failure(exc)
                                else:
                                    if download not in route.downloads:
                                        self.download_events.append("detail page" if owner == page else "popup")
                                    raise _DownloadReady
                            self.access.check_all()
                            if not self.connected():
                                raise PlaywrightError("Persistent browser context has been closed.")
                            active = next((tab for tab in reversed(list(self.context.pages) + route.pages) if not tab.is_closed()), None)
                            if active is None or time.monotonic() >= deadline:
                                raise PlaywrightTimeoutError("No download event after observing the current download pages.")
                            active.wait_for_timeout(200)
                            if route.downloads:
                                continue
                            for tab in reversed(route.pages):
                                if tab.is_closed() or (tab, tab.url) in attempted:
                                    continue
                                follow = followup_entry(tab, expected_kind, route.content_types.get(tab, ""))
                                if follow:
                                    self.logger.info("Following %s; url=%s", follow[1], safe_url(tab.url))
                                    entry_details(follow[0], self.logger)
                                    raise _FollowPage(tab, follow[0])
                except _DownloadReady:
                    break
                except _FollowPage as follow:
                    owner, control = follow.page, follow.entry
                    continue
                except PlaywrightError as exc:
                    self.log_failure(exc)
                    self.access.check_all()
                    if route.downloads:
                        download = route.downloads[0]
                        break
                    if not self.connected() or not (isinstance(exc, PlaywrightTimeoutError) or target_closed_error(exc)):
                        raise
                    if href and not href_used and attempt < 3:
                        href_used = True
                        owner = self.context.new_page()
                        route.add(owner)
                        control = None
                        self.logger.info("Trying original page-provided href once: %s", safe_url(href))
                        continue
                    break
            if download is None:
                raise ManualDownloadRequired("Page-provided download routes did not produce a file; manual download is required.")
            self.access.check_all()
            self.stage = "save download to staging"
            download.save_as(str(destination))
            self.access.check_all()

    def manual_save(self, paper, destination, since_ns, read_input):
        from app.manual_download import receive_manual_file

        self.stage = "wait for manual download"
        if not self.connected():
            raise UserStopped("Browser disconnected. Use download --resume-manual to import a manually saved file.")
        page = next((tab for tab in reversed(self.paper_pages) if not tab.is_closed()), None)
        if page is None:
            page = self.context.new_page()
            self.paper_pages.append(page)
            navigate(page, paper.detail_url, self.access, self.logger)
        page.bring_to_front()
        print("Automatic download could not be completed.\nThe paper detail/download page remains open.\nPlease download this paper manually.")
        with DownloadRoute(self, page) as route:
            for tab in self.paper_pages:
                if not tab.is_closed():
                    route.add(tab)

            def poll():
                if not self.connected():
                    raise UserStopped("Browser disconnected. Manual download checkpoint saved; use download --resume-manual.")
                active = next((tab for tab in reversed(self.context.pages) if not tab.is_closed()), None)
                if active:
                    active.wait_for_timeout(200)
                self.access.check_all()
                events, route.downloads = route.downloads, []
                return events

            receive_manual_file(paper, destination, since_ns, read_input, poll=poll)
