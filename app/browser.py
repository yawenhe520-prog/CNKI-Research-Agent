import json
import os
import re
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from app import selectors as S
from app.download_diagnostics import BrowserLifecycle, log_download_failure
from app.session import SessionState, has_saved_session, profile_lock, profile_path
from app.utils import (
    AgentError, ENTRY_PATH, ROOT, STATE_PATH, NavigationError, SelectorError, UserStopped,
    browser_error_message, safe_url, write_private_json,
)


# Playwright's is_visible() does not reject opacity:0 or off-screen remnants.
# Check rendered geometry as well, without reading page text or input values.
VISIBLE_ELEMENT_JS = """element => {
    let left = 0, top = 0, right = window.innerWidth, bottom = window.innerHeight;
    for (let node = element; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (Number(style.opacity) === 0 || style.display === 'none' ||
            style.contentVisibility === 'hidden') return false;
        if (node !== element) {
            const rect = node.getBoundingClientRect();
            if (['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowX)) {
                left = Math.max(left, rect.left); right = Math.min(right, rect.right);
            }
            if (['hidden', 'clip', 'scroll', 'auto'].includes(style.overflowY)) {
                top = Math.max(top, rect.top); bottom = Math.min(bottom, rect.bottom);
            }
        }
    }
    return Array.from(element.getClientRects()).some(rect =>
        Math.min(rect.right, right) > Math.max(rect.left, left) &&
        Math.min(rect.bottom, bottom) > Math.max(rect.top, top));
}"""


def actually_visible(element):
    return element.is_visible() and element.evaluate(VISIBLE_ELEMENT_JS)


def has_visible(locator):
    # A hidden first match must not mask a later visible verification dialog.
    return any(actually_visible(element) for element in locator.all())


def advanced_search_ready(page):
    return has_visible(page.locator(S.SEARCH_INPUT)) and has_visible(page.locator(S.SEARCH_BUTTON))


def usable_cnki_page(page):
    return advanced_search_ready(page) or has_visible(page.locator(S.DETAIL_TITLE)) or has_visible(page.locator(S.RESULT_TABLE))


def institutional_indicator(page):
    # ecpHeaderContainer was inspected on CNKI's current pages. Only inspect
    # its rendered institutional label, never article text or account values.
    names = re.compile(r"大学|学院|研究院|研究所|图书馆|机构用户|University|College|Institute|Library", re.I)
    return has_visible(page.locator("#ecpHeaderContainer").get_by_text(names))


def authentication_reason(reason):
    return bool(reason and ("authentication" in reason.lower() or "login" in reason.lower()))


# Match route components, never arbitrary keywords or nested return URLs.
BLOCKED_ROUTE = re.compile(
    r"(?:^|/)(captcha|verifycode|wafverify|security-check|login|signin|auth|"
    r"authentication|authserver|passport|oauth2?|sso|cas|redirect|redirecting|"
    r"error|403|429)(?:\.(?:html?|aspx?|jsp))?(?=/|$)", re.I,
)
ROUTE_PARAMETERS = {"page", "view", "route", "action"}


def login_url_rejection(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return "URL must be HTTP(S) with a hostname"
    if parsed.username is not None or parsed.password is not None:
        return "URL contains embedded credentials"
    host_label = parsed.hostname.split(".")[0].lower()
    if host_label in {"login", "authserver", "passport", "sso"}:
        return f"hostname identifies an authentication endpoint ({host_label})"
    match = BLOCKED_ROUTE.search(unquote(parsed.path))
    if match:
        return f"path contains restricted route '{match.group(1).lower()}'"
    fragment = urlsplit(unquote(parsed.fragment).lstrip("!"))
    match = BLOCKED_ROUTE.search(fragment.path) if "=" not in fragment.path else None
    if match:
        return f"fragment route contains '{match.group(1).lower()}'"
    fragment_query = fragment.query or (fragment.path if "=" in fragment.path else "")
    for location, parameters in (("query", parsed.query), ("fragment", fragment_query)):
        for key, value in parse_qsl(parameters, keep_blank_values=True):
            if key.lower() in ROUTE_PARAMETERS:
                match = BLOCKED_ROUTE.search(urlsplit(value).path)
                if match:
                    return f"{location} parameter '{key.lower()}' selects restricted route '{match.group(1).lower()}'"
    return None


def login_url_diagnostic(url):
    """Keep URL structure useful for SAVE diagnostics without logging secrets."""
    parsed = urlsplit(url)

    def parameters(text):
        values = []
        for key, value in parse_qsl(text, keep_blank_values=True):
            # Unknown values are private by default. Only known public UI codes
            # and explicit restricted-route names are shown in ordinary logs.
            public = (
                key.lower() == "language" and value.upper() in {"CHS", "CHT", "EN"}
                or key.lower() == "uniplatform" and value == "NZKPT"
                or key.lower() in ROUTE_PARAMETERS and BLOCKED_ROUTE.fullmatch(value)
            )
            values.append(f"{quote(key, safe='')}={value if public else '[redacted]'}")
        return "&".join(values)

    result = safe_url(url)
    if parsed.query:
        result += "?" + parameters(parsed.query)
    if parsed.fragment:
        fragment = urlsplit(unquote(parsed.fragment).lstrip("!"))
        if "=" in fragment.path and not fragment.query:
            result += "#" + parameters(fragment.path)
        else:
            # Arbitrary anchors can contain tokens; retain only known UI routes.
            parts = fragment.path.strip("/").split("/")
            public = all(part.lower() in {"starter", "advanced", "advsearch", "search", "subject"} or BLOCKED_ROUTE.fullmatch(part) for part in parts)
            result += "#" + (fragment.path if public else "[redacted]")
            if fragment.query:
                result += "?" + parameters(fragment.query)
    return result


class AccessGuard:
    def __init__(self, context, logger, read_input=input, *, settings=None, session=None):
        self.context, self.settings, self.session = context, settings, session
        self.logger = logger
        self.read_input = read_input
        self.blocked = None
        self.retired_auth_pages = {}
        context.on("response", self.on_response)

    def on_response(self, response):
        if response.status in {403, 429}:
            self.blocked = (response.status, safe_url(response.url))

    def reason(self, page):
        if self.blocked:
            return f"HTTP {self.blocked[0]} at {self.blocked[1]}"
        visible_frames = []
        for frame in page.frames:
            ancestor = frame
            while ancestor != page.main_frame:
                if not actually_visible(ancestor.frame_element()):
                    break
                ancestor = ancestor.parent_frame
            else:
                visible_frames.append(frame)
        for frame in visible_frames:
            if has_visible(frame.locator(S.CHALLENGE_WIDGET)):
                return "A verification widget is visible"
            for phrase in S.CHALLENGE_TEXT:
                if has_visible(frame.get_by_text(phrase, exact=True)):
                    return f"CNKI requests manual action: {phrase}"
        # Institutional/IP access is sufficient. Optional personal-login controls
        # and stale authentication URLs must not invalidate a usable search form.
        if advanced_search_ready(page):
            return None
        if self.retired_auth_pages.get(page) == page.url:
            return None
        route = urlsplit(page.url)
        if re.search(r"(?:login|authserver|passport|sso|cas)(?:[./-]|$)", f"{route.hostname}{route.path}", re.I):
            return "CNKI/university authentication page. Run: python agent.py login"
        for frame in visible_frames:
            if has_visible(frame.locator(S.PASSWORD)):
                return "A login form is visible. Run: python agent.py login"
            for phrase in S.AUTH_REQUIRED_TEXT:
                if has_visible(frame.get_by_text(phrase, exact=True)):
                    return f"CNKI/university authentication required: {phrase}. Run: python agent.py login"
        return None

    def institutional_ready(self, page):
        return (not page.is_closed() and not login_url_rejection(page.url)
                and self.reason(page) is None and usable_cnki_page(page) and institutional_indicator(page))

    def recover_authentication(self, page, read_input=None):
        from app.models import Settings
        settings = self.settings or Settings()
        read_input = read_input or self.read_input
        if self.session:
            self.session.record(expired=True)
        stale = {tab: tab.url for tab in self.context.pages
                 if not tab.is_closed() and authentication_reason(self.reason(tab))}
        verification = None
        while True:
            active = next((tab for tab in reversed(self.context.pages) if not tab.is_closed()), None)
            if active is None:
                raise UserStopped("Authentication context was closed. Run: python agent.py login")
            target = page if not page.is_closed() else active
            target.bring_to_front()
            self.logger.warning("Manual institutional authentication required; page=%s", safe_url(target.url))
            print("CNKI session expired. Complete university/CNKI authentication in this browser.")
            answer = read_input("After institutional access is restored, press Enter; q to stop: ")
            if answer.strip().lower() == "q":
                raise UserStopped("Authentication remains pending. Run: python agent.py login if this context cannot recover.")
            self.blocked = None
            if verification is None or verification.is_closed():
                verification = self.context.new_page()
            try:
                entries = [tab.url for tab in self.context.pages if not tab.is_closed()
                           and not login_url_rejection(tab.url) and advanced_search_ready(tab)]
                verification.goto(entries[-1] if entries else search_entry(settings), wait_until="domcontentloaded")
                deadline = time.monotonic() + settings.timeout_ms / 1000
                while time.monotonic() < deadline:
                    if self.institutional_ready(verification):
                        if self.session:
                            self.session.record(institutional=True, authentication=True)
                            write_private_json(self.session.state_path.parent / "search_entry.json", {"search_url": verification.url})
                        self.retired_auth_pages.update(stale)
                        self.logger.info("Institutional access restored; profile and state backup saved")
                        print("CNKI institutional access restored. Session saved; continuing the current task.")
                        return
                    if self.reason(verification):
                        break
                    verification.wait_for_timeout(200)
            except PlaywrightError as exc:
                self.logger.warning("Authentication verification did not finish: %s", browser_error_message(exc))
            page = verification
            stale.update({tab: tab.url for tab in self.context.pages
                          if not tab.is_closed() and authentication_reason(self.reason(tab))})
            print("Institutional access is not yet confirmed on a fresh CNKI page. The browser remains open.")

    def check(self, page):
        while reason := self.reason(page):
            if authentication_reason(reason):
                self.recover_authentication(page)
                return True
            self.logger.warning("Paused: %s; page=%s", reason, safe_url(page.url))
            page.bring_to_front()
            print(f"\nPaused: {reason}")
            print("需要人工处理，请在浏览器中完成验证后继续。")
            print("The browser remains open while you handle this restriction.")
            answer = self.read_input("Handle the page manually (reload it yourself if necessary), then press Enter; q to stop: ")
            if answer.strip().lower() == "q":
                raise UserStopped("Stopped at an access restriction. No automatic retry was made.")
            self.blocked = None
            page.wait_for_timeout(200)

    def delay(self, page, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.check(page)
            page.wait_for_timeout(min(200, max(1, (deadline - time.monotonic()) * 1000)))
        self.check(page)


@contextmanager
def browser_session(settings, logger, load_state=True, *, accept_downloads=False):
    if settings.browser_mode == "external_cdp":
        with external_browser_session(settings, logger, load_state=load_state, accept_downloads=accept_downloads) as opened:
            yield opened
        return
    engine = settings.browser_engine
    if load_state and not has_saved_session(STATE_PATH, engine):
        raise AgentError("未找到登录状态，请先运行：python agent.py login")
    temporary_root = ROOT / "work" / "browser"
    temporary_root.mkdir(parents=True, exist_ok=True)
    with profile_lock(STATE_PATH, logger, browser_engine=engine), sync_playwright() as playwright:
        profile = profile_path(STATE_PATH, engine)
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        initialized = profile / ".agent_initialized"
        executable = playwright.chromium.executable_path if engine == "chromium" else None
        launch_options = {"channel": "chrome"} if engine == "chrome" else {}
        try:
            logger.info("Persistent context launch requested once; agent_pid=%s; engine=%s; executable=%s; profile=%s", os.getpid(), engine, executable, profile)
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                headless=False,
                downloads_path=str(temporary_root),
                accept_downloads=accept_downloads,
                viewport={"width": 1280, "height": 900},
                **launch_options,
            )
        except PlaywrightError as exc:
            log_download_failure(logger, exc, stage="launch persistent context", browser_engine=engine,
                                 executable_path=executable, profile_directory=str(profile))
            if engine == "chromium" and "Executable doesn't exist" in str(exc):
                raise AgentError("Playwright Chromium is not installed. Run: python -m playwright install chromium") from None
            raise AgentError(
                f"{engine} could not start ({browser_error_message(exc)}). "
                "If Codex reports a macOS sandbox error, "
                "run this command in your macOS Terminal. See README.md."
            ) from None
        lifecycle = None
        try:
            lifecycle = BrowserLifecycle(context, STATE_PATH, logger, browser_engine=engine, executable_path=executable)
            if not initialized.is_file():
                logger.info("New %s profile; authenticate manually. Existing backup is not imported.", engine)
                initialized.touch(mode=0o600)
            context.set_default_timeout(settings.timeout_ms)
            context.set_default_navigation_timeout(settings.timeout_ms)
            logger.info("Dedicated persistent CNKI profile opened")
            session = SessionState(context, STATE_PATH, engine)
            guard = AccessGuard(context, logger, settings=settings, session=session)
            try:
                yield context, guard
            except PlaywrightError as exc:
                logger.error("Browser operation failed: %s; pages=%s", browser_error_message(exc), [safe_url(tab.url) for tab in context.pages if not tab.is_closed()])
                raise
            else:
                usable = [] if lifecycle.context_closed else [tab for tab in context.pages if not tab.is_closed() and guard.reason(tab) is None and usable_cnki_page(tab)]
                if usable:
                    session.record(institutional=any(guard.institutional_ready(tab) for tab in usable))
        finally:
            if lifecycle is not None:
                lifecycle.request_shutdown()
            else:
                logger.info("Agent requesting context.close after context initialization failure")
            try:
                context.close()
            except PlaywrightError as exc:
                log_download_failure(logger, exc, stage="close context at command exit", context=context)
            logger.info("Persistent context scope exited; Playwright runtime will stop.")


@contextmanager
def external_browser_session(settings, logger, load_state=True, *, accept_downloads=False):
    from app.external_browser import CDP_ENDPOINT, CHROME_EXECUTABLE, NOT_RUNNING, require_external_browser

    with profile_lock(STATE_PATH, logger, browser_engine="chrome", browser_mode="external_cdp"):
        require_external_browser(STATE_PATH)
        if load_state and not has_saved_session(STATE_PATH, "chrome", "external_cdp"):
            raise AgentError("This external CNKI profile has not been initialized. Run: python agent.py login")
        artifacts = ROOT / "work" / "cdp_browser"
        artifacts.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Stopping this runtime disconnects CDP. It owns no Chrome process.
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.connect_over_cdp(CDP_ENDPOINT, timeout=settings.timeout_ms,
                                                               is_local=True, no_defaults=not accept_downloads,
                                                               artifacts_dir=str(artifacts))
            except PlaywrightError:
                raise AgentError(NOT_RUNNING) from None
            if not browser.contexts:
                raise AgentError("External Chrome has no persistent default context. Restart it with python agent.py browser-start.")
            context = browser.contexts[0]
            lifecycle = BrowserLifecycle(context, STATE_PATH, logger, browser_engine="chrome",
                                         browser_mode="external_cdp", executable_path=str(CHROME_EXECUTABLE))
            try:
                context.set_default_timeout(settings.timeout_ms)
                context.set_default_navigation_timeout(settings.timeout_ms)
                session = SessionState(context, STATE_PATH, "chrome", "external_cdp")
                guard = AccessGuard(context, logger, settings=settings, session=session)
                profile = profile_path(STATE_PATH, "chrome", "external_cdp")
                (profile / ".agent_initialized").touch(mode=0o600, exist_ok=True)
                logger.info("Attached to external CNKI Chrome; endpoint=%s; profile=%s; downloads=%s", CDP_ENDPOINT, profile, accept_downloads)
                yield context, guard
                usable = [] if not browser.is_connected() else [tab for tab in context.pages
                          if not tab.is_closed() and guard.reason(tab) is None and usable_cnki_page(tab)]
                if usable:
                    session.record(institutional=any(guard.institutional_ready(tab) for tab in usable))
            finally:
                lifecycle.detach_requested = True
                if browser.is_connected():
                    try:
                        # connect_over_cdp enables Playwright download events.
                        # Restore normal manual downloads in the resident browser.
                        protocol = browser.new_browser_cdp_session()
                        try:
                            protocol.send("Browser.setDownloadBehavior", {"behavior": "default"})
                        finally:
                            protocol.detach()
                    except PlaywrightError:
                        logger.warning("Could not restore external Chrome download behavior before CDP detach.")
                else:
                    print("External browser disconnected; no automatic restart.\nRun: python agent.py browser-start\nThen rerun the same task command; completed files will be reused.")
                logger.info("Disconnecting Playwright CDP only; external browser/context will not be closed.")


def require_visible(page, selector, guard, timeout_ms):
    deadline = time.monotonic() + timeout_ms / 1000
    locator = page.locator(selector).first
    while time.monotonic() < deadline:
        guard.check(page)
        if locator.is_visible():
            return locator
        page.wait_for_timeout(200)
    raise SelectorError(f"Selector unavailable: {selector}; page={safe_url(page.url)}; timeout={timeout_ms}ms")


def navigate(page, url, guard, logger):
    guard.check(page)
    logger.info("Opening %s", safe_url(url))
    try:
        page.goto(url, wait_until="domcontentloaded")
    except PlaywrightError as exc:
        guard.check(page)
        raise NavigationError(f"Navigation failed at {safe_url(url)}: {browser_error_message(exc)}") from None
    if guard.check(page) is True:
        # Authentication may have completed in another tab. Restore the
        # originally requested URL in the caller's existing page once.
        page.goto(url, wait_until="domcontentloaded")
        if guard.check(page) is True:
            raise NavigationError("Authentication recurred after restoring the requested page.")


def search_entry(settings):
    if ENTRY_PATH.exists():
        try:
            url = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["search_url"]
            if urlsplit(url).scheme not in {"http", "https"}:
                raise ValueError
            return url
        except (ValueError, KeyError):
            raise AgentError("Saved search entry is invalid. Run: python agent.py login") from None
    return str(settings.search_url)


def login(settings, logger, entry_url=None, *, force=False):
    with browser_session(settings, logger, load_state=False) as (context, guard):
        page = context.new_page()
        try:
            page.goto(entry_url or search_entry(settings), wait_until="domcontentloaded")
        except PlaywrightError as exc:
            print(f"Initial page did not load ({browser_error_message(exc)}). Navigate manually in this browser.")
        if not force:
            page.wait_for_timeout(min(settings.timeout_ms, settings.request_delay_seconds * 1000))
        if not force and guard.institutional_ready(page):
            SessionState(context, STATE_PATH, settings.active_browser_engine, settings.browser_mode).record(institutional=True, authentication=True)
            if advanced_search_ready(page):
                write_private_json(ENTRY_PATH, {"search_url": page.url})
            print("CNKI institutional session is already available.")
            return
        print("Confirm existing institutional access, or complete CNKI / university / VPN authentication in this browser.")
        print("Institutional access (for example, your university shown on CNKI) is sufficient; no personal account is required.")
        print("Then open CNKI Advanced Search in the SAME browser window (a new tab is fine).")
        print("No passwords are read or filled. The dedicated profile persists automatically; SAVE confirms access and refreshes its backup.")
        while True:
            answer = input("Type SAVE after confirming access, or q to cancel: ").strip()
            if answer.lower() == "q":
                raise UserStopped("Login cancelled. Dedicated profile changes are retained; no SAVE confirmation was recorded.")
            if answer != "SAVE":
                continue
            open_pages = [tab for tab in context.pages if not tab.is_closed()]
            for tab in open_pages:
                logger.info("SAVE current URL (private values redacted): %s", login_url_diagnostic(tab.url))
            candidates = [tab for tab in open_pages if advanced_search_ready(tab)]
            if not candidates:
                for tab in open_pages:
                    logger.warning("SAVE rejected: %s; URL=%s", login_url_rejection(tab.url) or "advanced-search form is not visible", login_url_diagnostic(tab.url))
                print("Advanced Search is not visible. Open it after login, then type SAVE again.")
                continue
            page = candidates[-1]
            # The user has handled earlier response failures; recheck the current page.
            guard.blocked = None
            guard.check(page)
            rejection = login_url_rejection(page.url)
            if rejection:
                logger.warning("SAVE rejected: %s; URL=%s", rejection, login_url_diagnostic(page.url))
                print(f"Cannot save this page: {rejection}. Open Advanced Search, then SAVE again.")
                continue
            if not advanced_search_ready(page):
                logger.warning("SAVE rejected: advanced-search form is no longer visible; URL=%s", login_url_diagnostic(page.url))
                print("Return to Advanced Search after verification, then SAVE again.")
                continue
            session = SessionState(context, STATE_PATH, settings.active_browser_engine, settings.browser_mode)
            session.record(institutional=True, authentication=True)
            write_private_json(ENTRY_PATH, {"search_url": page.url})
            logger.info("User-confirmed browser state saved; entry=%s", login_url_diagnostic(page.url))
            print(f"Saved data/{session.state_path.name} (private session data). Access was confirmed by you; it is not independently verified.")
            return
