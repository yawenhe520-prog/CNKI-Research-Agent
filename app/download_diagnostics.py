"""Download failures with useful messages and no authentication values."""
import re
import traceback

from app.session import pid_alive, profile_ownership, profile_path
from app.utils import safe_url


def redact_diagnostic(text):
    def public_url(match):
        try:
            return safe_url(match[0])
        except ValueError:
            return '[invalid URL redacted]'

    text = re.sub(r'https?://[^\s<>"\']+', public_url, str(text))
    text = re.sub(r'''(?im)^([^\n]*?\b(?:cookies?|set-cookie|authorization|proxy-authorization)["']?\s*[:=]).*''',
                  r'\1 [redacted]', text)
    text = re.sub(
        r'''(?ix)(["']?(?:password|passwd|pwd|cookies?|set-cookie|authorization|proxy-authorization|'''
        r'''[\w-]*token|secret|ticket|credential[\w-]*|sessionid|sid)["']?\s*[:=]\s*)'''
        r'''(?:"[^"\n]*"|'[^'\n]*'|[^\s,;}]+)''', r'\1[redacted]', text)
    return re.sub(r'(?i)\bBearer\s+[^\s,"\'}]+', 'Bearer [redacted]', text)


def exception_chain(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def download_error_message(exc):
    messages = []
    for error in exception_chain(exc):
        message = str(error).split('\nBrowser logs:', 1)[0]
        messages.append(f'{type(error).__name__}: {message}')
    return redact_diagnostic('; caused by '.join(dict.fromkeys(messages)))


def target_closed_error(exc):
    return any(type(error).__name__ == 'TargetClosedError' or re.search(
        r'targetclosederror|(?:page|popup|target|browser|context).*?\bclosed\b',
        str(error), re.I) for error in exception_chain(exc))


class BrowserLifecycle:
    """Record closure ordering; PID comes from Chrome's own profile lock."""
    def __init__(self, context, state_path, logger, *, browser_engine="chromium", executable_path=None, browser_mode="playwright"):
        self.context, self.state_path, self.logger = context, state_path, logger
        self.browser_engine, self.executable_path = browser_engine, executable_path
        self.browser_mode, self.detach_requested = browser_mode, False
        self.profile_directory = str(profile_path(state_path, browser_engine, browser_mode))
        self.browser_pid = profile_ownership(state_path, browser_engine, browser_mode)["browser_pid"]
        self.exit_code = self.exit_signal = None
        self.shutdown_requested = self.context_closed = False
        self.paper_index = None
        self.paper_id = self.paper_title = self.current_page = None
        context._cnki_lifecycle = self
        context.on("close", self.context_did_close)
        context.on("page", self.watch_page)
        if context.browser is not None:
            context.browser.on("disconnected", self.browser_disconnected)
        for page in context.pages:
            self.watch_page(page)
        logger.info("Persistent context created: %s", self.snapshot())

    def snapshot(self):
        ownership = profile_ownership(self.state_path, self.browser_engine, self.browser_mode)
        browser = self.context.browser
        return ownership | {
            "browser_engine": self.browser_engine, "executable_path": self.executable_path,
            "browser_mode": self.browser_mode, "cdp_detach_requested": self.detach_requested,
            "profile_directory": self.profile_directory,
            "browser_pid": self.browser_pid,
            "browser_pid_alive": pid_alive(self.browser_pid) if self.browser_pid else None,
            "browser_exit_code": self.exit_code, "browser_exit_signal": self.exit_signal,
            "context_closed": self.context_closed,
            "browser_connected": browser.is_connected() if browser is not None else None,
            "context_page_count": len(self.context.pages), "current_paper_index": self.paper_index,
            "current_paper_id": self.paper_id, "current_paper_title": self.paper_title,
            "current_url": safe_url(self.current_page.url) if self.current_page is not None else None,
            "agent_requested_shutdown": self.shutdown_requested,
        }

    def watch_page(self, page):
        def closed(*args):
            self.logger.info("Page closed; url=%s; page_is_closed=%s; %s", safe_url(page.url), page.is_closed(), self.snapshot())

        def crashed(*args):
            self.logger.error("Page crashed; url=%s; %s", safe_url(page.url), self.snapshot())

        page.on("close", closed)
        page.on("crash", crashed)

    def context_did_close(self, *args):
        self.context_closed = True
        self.logger.warning("Persistent context close event: %s", self.snapshot())

    def browser_disconnected(self, *args):
        self.logger.warning("Browser disconnected event: %s", self.snapshot())

    def request_shutdown(self):
        self.shutdown_requested = True
        self.logger.info("Agent requesting context.close at command exit: %s", self.snapshot())

    def observe_exception(self, exc):
        for error in exception_chain(exc):
            if match := re.search(r'<launching> (.+?) --', str(error)):
                self.executable_path = match[1]
            if match := re.search(r'<launched> pid=(\d+)', str(error)):
                self.browser_pid = int(match[1])
            if match := re.search(r'process did exit: exitCode=([^,\s]+),? signal=([^\s>]+)', str(error)):
                self.exit_code, self.exit_signal = match.groups()


def log_download_failure(logger, exc, *, stage, context=None, page=None, context_closed=False,
                         popups=(), download_events=(), paper_index=None, browser_engine=None,
                         executable_path=None, profile_directory=None):
    browser = context.browser if context is not None else None
    lifecycle = context.__dict__.get('_cnki_lifecycle') if context is not None else None
    if lifecycle:
        lifecycle.observe_exception(exc)
        if page is not None:
            lifecycle.current_page = page
    state = {
        'browser_engine': browser_engine, 'executable_path': executable_path, 'profile_directory': profile_directory,
        'stage': stage,
        'current_url': safe_url(page.url) if page is not None else 'no page',
        'page_is_closed': page.is_closed() if page is not None else None,
        'context_closed': context_closed,
        'browser_connected': browser.is_connected() if browser is not None else None,
        'pages': [{'url': safe_url(tab.url), 'closed': tab.is_closed()} for tab in context.pages] if context is not None else [],
        'popup_count': len(popups),
        'download_events': list(download_events),
        'context_page_count': len(context.pages) if context is not None else 0,
        'current_paper_index': paper_index,
    }
    if lifecycle:
        state.update(lifecycle.snapshot())
    # Include suppressed navigation causes, but never traceback locals.
    trace = '\nCaused by:\n'.join('Traceback (most recent call last):\n' + ''.join(traceback.format_tb(error.__traceback__))
                                 + f'{type(error).__name__}: ' + str(error).split('\nBrowser logs:', 1)[0]
                                 for error in exception_chain(exc))
    logger.error('Download failure: %s\nState: %s\n%s', download_error_message(exc), state, redact_diagnostic(trace))
    browser_logs = []
    for error in exception_chain(exc):
        browser_logs.extend(str(error).partition('\nBrowser logs:\n')[2].splitlines())
    if browser_logs:
        logger.error('Browser diagnostic log (one copy; launch lines describe the original launch):\n%s',
                     redact_diagnostic('\n'.join(dict.fromkeys(browser_logs))))
