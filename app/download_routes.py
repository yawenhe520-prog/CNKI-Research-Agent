"""Observe one paper's page-provided download routes without issuing API requests."""
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from app import selectors as S
from app.utils import AgentError, safe_url


class ManualDownloadRequired(AgentError):
    pass


def entry_details(entry, logger):
    details = entry.evaluate("""node => ({
        tag: node.tagName.toLowerCase(), href: node.href || '',
        target: node.getAttribute('target') || '',
        onclick: node.hasAttribute('onclick') ? '[present; redacted]' : null,
        data: Object.fromEntries(Array.from(node.attributes)
            .filter(a => a.name.startsWith('data-')).map(a => [a.name, '[redacted]']))
    })""")
    if not isinstance(details, dict):
        return None
    href = details.get("href", "")
    parsed = urlsplit(href)
    usable = parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password
    route = "direct PDF URL" if parsed.path.lower().endswith(".pdf") else "intermediate/unknown"
    logger.info("Download entry: %s; route=%s (confirmed by subsequent page/response)",
                details | {"href": safe_url(href) if usable else "[no HTTP(S) href]",
                           "onclick": "[present; redacted]" if details.get("onclick") else None,
                           "data": {key: "[redacted]" for key in details.get("data", {})},
                           "target": details.get("target") if details.get("target") in {"", "_blank", "_self", "_top", "_parent"} else "[named target]"}, route)
    return href if usable else None


def followup_entry(page, expected_kind, content_type=""):
    scopes = [page] + [frame for frame in page.frames if frame != page.main_frame]
    viewer = "application/pdf" in content_type
    for scope in scopes:
        viewer = viewer or any(node.is_visible() for node in scope.locator(
            'embed[type="application/pdf"], object[type="application/pdf"], pdf-viewer').all())
        candidates = []
        for kind, label, selector in S.DOWNLOAD_ENTRIES:
            if kind == expected_kind:
                candidates.extend((scope.get_by_role("link", name=label, exact=True),
                                   scope.get_by_role("button", name=label, exact=True), scope.locator(selector)))
        if viewer and expected_kind == "pdf":
            label = re.compile(r"^(?:Download(?: file)?|Save(?: file)?|下载(?:文件)?|保存(?:文件)?)$", re.I)
            candidates.extend((scope.get_by_role("button", name=label), scope.get_by_role("link", name=label)))
        for locator in candidates:
            for entry in locator.all():
                if entry.is_visible() and entry.is_enabled() and entry.get_attribute("aria-disabled") != "true":
                    return entry, "PDF viewer" if viewer else "intermediate download page"
    return None


class DownloadRoute:
    """Listeners exist only while handling one selected paper, including manual clicks."""
    def __init__(self, browser, page):
        self.browser, self.context, self.page = browser, browser.context, page
        self.baseline = list(self.context.pages)
        self.pages, self.downloads, self.listeners = [], [], []
        self.content_types, self.last_urls = {}, {}

    def listen(self, emitter, name, callback):
        emitter.on(name, callback)
        self.listeners.append((emitter, name, callback))

    def add(self, page):
        if page in self.pages:
            return
        self.pages.append(page)
        if page not in self.browser.paper_pages:
            self.browser.paper_pages.append(page)
        if page != self.page and page not in self.browser.popups:
            self.browser.popups.append(page)

        def downloaded(download):
            if download not in self.downloads:
                self.downloads.append(download)
                self.browser.download_events.append("detail page" if page == self.page else "popup")

        self.listen(page, "download", downloaded)
        self.listen(page, "popup", self.add)

    def new_page(self, page):
        if page not in self.baseline:
            self.add(page)

    def response(self, response):
        try:
            page = response.frame.page
            if page in self.pages or page not in self.baseline:
                self.add(page)
                kind = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if response.request.is_navigation_request() or kind == "application/pdf":
                    self.content_types[page] = kind
                    self.browser.logger.info("Download response: url=%s; status=%s; content_type=%s",
                                             safe_url(response.url), response.status, kind)
        except PlaywrightError:
            pass  # A temporary popup may have closed before its response is delivered.

    def discover(self):
        for page in list(self.context.pages):
            self.new_page(page)
        for page in self.pages:
            if self.last_urls.get(page) != page.url:
                self.last_urls[page] = page.url
                self.browser.logger.info("Download navigation: url=%s; closed=%s; content_type=%s",
                                         safe_url(page.url), page.is_closed(), self.content_types.get(page, "unknown"))

    def __enter__(self):
        self.add(self.page)
        self.listen(self.context, "page", self.new_page)
        self.listen(self.context, "response", self.response)
        return self

    def __exit__(self, *args):
        for emitter, name, callback in reversed(self.listeners):
            emitter.remove_listener(name, callback)
