import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright._impl._errors import TargetClosedError
from pydantic import ValidationError

import agent
from app import browser, external_browser as external
from app.download import run_download
from app.download_store import Library, Manifest
from app.models import Settings
from app.session import SessionState, has_saved_session, profile_lock, profile_path
from app.status import status_report
from app.utils import AgentError, UserStopped, load_settings
from tests.test_download_lifecycle import batch_setup
from tests.test_download_selection import synthetic_pdf
from tests.test_login import page_with_form
from tests.test_session import persistent_setup


def external_setup(tmp_path, monkeypatch, *, initialized=True, existing_context=None):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path, backup=False)
    context = existing_context if existing_context is not None else context
    attached = MagicMock()
    attached.contexts = [context]
    attached.is_connected.return_value = True
    context.browser = attached
    context.storage_state.return_value = {"cookies": [], "origins": []}
    playwright.chromium.connect_over_cdp.return_value = attached
    profile = profile_path(state, "chrome", "external_cdp")
    profile.mkdir()
    if initialized:
        (profile / ".agent_initialized").touch()
    require = Mock()
    monkeypatch.setattr(external, "require_external_browser", require)
    runtime = browser.sync_playwright()
    return SimpleNamespace(state=state, context=context, playwright=playwright, browser=attached,
                           runtime=runtime, require=require, profile=profile)


def test_macos_default_is_external_with_explicit_playwright_fallback(monkeypatch):
    monkeypatch.setattr("app.models.sys.platform", "darwin")
    assert Settings().browser_mode == "external_cdp"
    assert Settings().active_browser_engine == "chrome"
    assert load_settings().browser_mode == "external_cdp"
    fallback = Settings(browser_mode="playwright", browser_engine="chromium")
    assert fallback.active_browser_engine == "chromium"
    with pytest.raises(ValidationError):
        Settings(browser_mode="invalid")


@pytest.mark.parametrize("command", ["login", "search", "review", "download", "status"])
def test_browser_mode_cli_override(command):
    assert agent.build_parser().parse_args([command, "--browser-mode", "playwright"]).browser_mode == "playwright"


def test_cli_browser_start_and_status_routing(monkeypatch):
    import app.status as status
    logger, start, show = Mock(), Mock(), Mock()
    monkeypatch.setattr(agent, "setup_logging", lambda: logger)
    monkeypatch.setattr(agent, "load_settings", lambda: Settings(browser_mode="external_cdp"))
    monkeypatch.setattr(external, "start_external_browser", start)
    monkeypatch.setattr(status, "print_status", show)
    assert agent.main(["browser-start"]) == 0
    start.assert_called_once_with(logger)
    assert agent.main(["status"]) == 0
    show.assert_called_once_with("chrome", "external_cdp")


@pytest.mark.parametrize("failure", [None, UserStopped("synthetic stop"), PlaywrightError("synthetic failure")])
@pytest.mark.parametrize("downloads", [False, True])
def test_cdp_attach_reuses_default_context_and_never_closes_external_browser(tmp_path, monkeypatch, failure, downloads):
    setup = external_setup(tmp_path, monkeypatch)

    def command():
        with browser.browser_session(Settings(browser_mode="external_cdp"), Mock(), accept_downloads=downloads) as (context, guard):
            assert context is setup.context
            assert guard.session.profile == setup.profile
            assert guard.session.state_path.name == "cdp_browser_state.json"
            if failure:
                raise failure

    if failure:
        with pytest.raises(type(failure)):
            command()
    else:
        command()
    setup.require.assert_called_once_with(setup.state)
    setup.playwright.chromium.connect_over_cdp.assert_called_once_with(
        external.CDP_ENDPOINT, timeout=30000, is_local=True, no_defaults=not downloads,
        artifacts_dir=str(tmp_path / "work/cdp_browser"))
    setup.playwright.chromium.launch_persistent_context.assert_not_called()
    setup.playwright.chromium.launch.assert_not_called()
    setup.browser.new_context.assert_not_called()
    setup.context.close.assert_not_called()
    setup.browser.close.assert_not_called()
    setup.runtime.__exit__.assert_called_once()
    protocol = setup.browser.new_browser_cdp_session.return_value
    protocol.send.assert_called_once_with("Browser.setDownloadBehavior", {"behavior": "default"})
    protocol.detach.assert_called_once()
    assert setup.context.__dict__["_cnki_lifecycle"].detach_requested
    assert setup.profile.with_suffix(".lock").read_text() == ""


def test_missing_external_browser_reports_start_command_without_launching(tmp_path, monkeypatch):
    setup = external_setup(tmp_path, monkeypatch)
    setup.require.side_effect = AgentError(external.NOT_RUNNING)
    with pytest.raises(AgentError, match="python agent.py browser-start"):
        with browser.browser_session(Settings(browser_mode="external_cdp"), Mock()):
            pytest.fail("Unavailable external browser")
    setup.playwright.chromium.connect_over_cdp.assert_not_called()
    setup.playwright.chromium.launch_persistent_context.assert_not_called()
    setup.browser.close.assert_not_called()


def test_external_search_missing_browser_stops_before_query_input(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agent, "STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(agent, "load_settings", lambda: Settings(browser_mode="external_cdp"))
    monkeypatch.setattr(agent, "setup_logging", Mock())
    collect = Mock(side_effect=AssertionError("No query should be collected before browser-start"))
    monkeypatch.setattr(agent, "collect_query", collect)
    monkeypatch.setattr(external, "require_external_browser", Mock(side_effect=AgentError(external.NOT_RUNNING)))
    assert agent.main(["search", "--dry-run"]) == 1
    collect.assert_not_called()
    assert external.NOT_RUNNING in capsys.readouterr().err


def test_connect_race_does_not_fallback_or_leak_endpoint_data(tmp_path, monkeypatch):
    setup = external_setup(tmp_path, monkeypatch)
    setup.playwright.chromium.connect_over_cdp.side_effect = PlaywrightError("synthetic-private-endpoint")
    with pytest.raises(AgentError) as caught:
        with browser.browser_session(Settings(browser_mode="external_cdp"), Mock()):
            pass
    assert str(caught.value) == external.NOT_RUNNING
    setup.playwright.chromium.launch_persistent_context.assert_not_called()
    setup.runtime.__exit__.assert_called_once()


def test_empty_context_list_is_not_replaced_by_incognito_context(tmp_path, monkeypatch):
    setup = external_setup(tmp_path, monkeypatch)
    setup.browser.contexts = []
    with pytest.raises(AgentError, match="no persistent default context"):
        with browser.browser_session(Settings(browser_mode="external_cdp"), Mock()):
            pass
    setup.browser.new_context.assert_not_called()
    setup.browser.close.assert_not_called()
    setup.runtime.__exit__.assert_called_once()


def test_manual_login_persists_across_cdp_attachments(tmp_path, monkeypatch):
    setup = external_setup(tmp_path, monkeypatch, initialized=False)
    monkeypatch.setattr(browser, "ENTRY_PATH", setup.state.parent / "search_entry.json")
    page, _ = page_with_form(institution=True)
    setup.context.pages = [page]
    setup.context.new_page.return_value = page
    read = Mock(return_value="SAVE")
    monkeypatch.setattr("builtins.input", read)
    settings = Settings(browser_mode="external_cdp")
    browser.login(settings, Mock(), force=True)
    assert has_saved_session(setup.state, "chrome", "external_cdp")
    assert not has_saved_session(setup.state, "chrome", "playwright")
    assert not setup.state.exists()  # Existing managed Chromium backup is separate.
    saved = json.loads((setup.state.parent / "cdp_session_status.json").read_text())
    assert saved["browser_mode"] == "external_cdp" and saved["last_successful_authentication"]
    browser.login(settings, Mock())
    read.assert_called_once()
    assert setup.playwright.chromium.connect_over_cdp.call_count == 2
    setup.context.set_storage_state.assert_not_called()
    setup.context.close.assert_not_called()
    setup.browser.close.assert_not_called()


def test_external_status_never_treats_old_profile_evidence_as_new_login(tmp_path, monkeypatch):
    state = tmp_path / "browser_state.json"
    context = Mock()
    context.storage_state.return_value = {"cookies": [], "origins": []}
    SessionState(context, state).record(institutional=True, authentication=True)
    monkeypatch.setattr(external, "probe_external_browser", lambda path: True)
    report = status_report(tmp_path / "searches", tmp_path, state, browser_mode="external_cdp")
    assert report["Browser mode"] == "external_cdp" and report["CDP endpoint"] == "available"
    assert report["Browser running"] == "yes" and report["CNKI institutional access"] == "unknown"
    profile_path(state, "chrome", "external_cdp").mkdir()
    SessionState(context, state, "chrome", "external_cdp").record(institutional=True, authentication=True)
    report = status_report(tmp_path / "searches", tmp_path, state, browser_mode="external_cdp")
    assert report["CNKI institutional access"] == "valid" and report["Persistent profile"].endswith("cnki_cdp_profile")
    monkeypatch.setattr(external, "probe_external_browser", lambda path: False)
    assert status_report(tmp_path / "searches", tmp_path, state, browser_mode="external_cdp")["CNKI institutional access"] == "unknown"


def test_external_agent_lock_allows_resident_chrome_but_excludes_second_agent(tmp_path):
    state = tmp_path / "browser_state.json"
    profile = profile_path(state, "chrome", "external_cdp")
    profile.mkdir()
    (profile / "SingletonLock").symlink_to(f"synthetic-host-{os.getpid()}")
    with profile_lock(state, browser_engine="chrome", browser_mode="external_cdp"):
        with pytest.raises(AgentError, match="already in use"):
            with profile_lock(state, browser_engine="chrome", browser_mode="external_cdp"):
                pytest.fail("Second Agent must not attach concurrently")


def native_probe_setup(tmp_path, monkeypatch, address="127.0.0.1:9222", listener_pid=None):
    monkeypatch.setattr(external.sys, "platform", "darwin")
    state = tmp_path / "browser_state.json"
    profile = profile_path(state, "chrome", "external_cdp")
    profile.mkdir()
    (profile / "SingletonLock").symlink_to(f"synthetic-host-{os.getpid()}")
    process = Mock(return_value=SimpleNamespace(returncode=0, stdout=f"p{listener_pid or os.getpid()}\nn{address}\n"))
    monkeypatch.setattr(external.subprocess, "run", process)
    endpoint = Mock(return_value=True)
    monkeypatch.setattr(external, "endpoint_available", endpoint)
    return state, process, endpoint


@pytest.mark.parametrize("address", ["127.0.0.1:9222", "[::1]:9222"])
def test_only_dedicated_loopback_listener_is_accepted(tmp_path, monkeypatch, address):
    state, process, endpoint = native_probe_setup(tmp_path, monkeypatch, address)
    assert external.probe_external_browser(state)
    assert process.call_args.args[0] == ["/usr/sbin/lsof", "-nP", "-iTCP:9222", "-sTCP:LISTEN", "-Fpn"]
    endpoint.assert_called_once()


@pytest.mark.parametrize("address", ["*:9222", "0.0.0.0:9222", "192.168.1.2:9222", "[::]:9222"])
def test_public_debugging_listener_is_refused(tmp_path, monkeypatch, address):
    state, _, endpoint = native_probe_setup(tmp_path, monkeypatch, address)
    with pytest.raises(AgentError, match="not restricted to localhost"):
        external.probe_external_browser(state)
    endpoint.assert_not_called()


def test_other_profile_on_9222_is_never_attached(tmp_path, monkeypatch):
    state, _, endpoint = native_probe_setup(tmp_path, monkeypatch, listener_pid=os.getpid() + 1)
    with pytest.raises(AgentError, match="another process/profile"):
        external.probe_external_browser(state)
    endpoint.assert_not_called()


@pytest.mark.parametrize("url,valid", [
    ("ws://127.0.0.1:9222/devtools/browser/synthetic", True),
    ("ws://example.invalid:9222/devtools/browser/synthetic", False),
    ("ws://127.0.0.1:9333/devtools/browser/synthetic", False),
    ("ws://user:synthetic@127.0.0.1:9222/devtools/browser/synthetic", False),
])
def test_endpoint_probe_does_not_follow_remote_websocket_urls(monkeypatch, url, valid):
    connection = MagicMock()
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps({"webSocketDebuggerUrl": url}).encode()
    factory = Mock(return_value=connection)
    monkeypatch.setattr(external.http.client, "HTTPConnection", factory)
    assert external.endpoint_available() is valid
    factory.assert_called_once_with("127.0.0.1", 9222, timeout=1)
    connection.close.assert_called_once()


def test_browser_start_detaches_stable_chrome_with_only_local_debugging(tmp_path, monkeypatch):
    state = tmp_path / "browser_state.json"
    chrome = tmp_path / "Google Chrome"
    chrome.touch()
    monkeypatch.setattr(external, "CHROME_EXECUTABLE", chrome)
    monkeypatch.setattr(external, "probe_external_browser", Mock(side_effect=[False, True]))
    # Avoid reserving a real TCP port in unit tests.
    monkeypatch.setattr(external.socket, "socket", MagicMock())
    process = Mock(pid=12345)
    process.poll.return_value = None
    launch = Mock(return_value=process)
    monkeypatch.setattr(external.subprocess, "Popen", launch)
    external.start_external_browser(Mock(), state)
    launch.assert_called_once()
    command = launch.call_args.args[0]
    assert command == [str(chrome), "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222",
                       f"--user-data-dir={tmp_path / 'cnki_cdp_profile'}", "--no-first-run", "--no-default-browser-check", "about:blank"]
    assert launch.call_args.kwargs["start_new_session"] and launch.call_args.kwargs["close_fds"]
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
    assert (tmp_path / "cnki_cdp_profile.lock").read_text() == ""
    assert (tmp_path / "cnki_cdp_profile").stat().st_mode & 0o777 == 0o700


def test_browser_start_reuses_running_process_without_second_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(external, "probe_external_browser", Mock(return_value=True))
    launch = Mock()
    monkeypatch.setattr(external.subprocess, "Popen", launch)
    external.start_external_browser(Mock(), tmp_path / "browser_state.json")
    launch.assert_not_called()


@pytest.mark.parametrize("reason", ["port_busy", "profile_busy", "startup_crash"])
def test_browser_start_failure_never_retries_or_terminates_existing_browser(tmp_path, monkeypatch, reason):
    state = tmp_path / "browser_state.json"
    chrome = tmp_path / "Google Chrome"
    chrome.touch()
    monkeypatch.setattr(external, "CHROME_EXECUTABLE", chrome)
    monkeypatch.setattr(external, "probe_external_browser", Mock(return_value=False))
    socket = MagicMock()
    monkeypatch.setattr(external.socket, "socket", socket)
    process = Mock(pid=12345)
    process.poll.return_value = -6
    launch = Mock(return_value=process)
    monkeypatch.setattr(external.subprocess, "Popen", launch)
    if reason == "port_busy":
        socket.return_value.__enter__.return_value.bind.side_effect = OSError("synthetic occupied port")
    elif reason == "profile_busy":
        profile = profile_path(state, "chrome", "external_cdp")
        profile.mkdir()
        (profile / "SingletonLock").symlink_to(f"synthetic-host-{os.getpid()}")
    with pytest.raises(AgentError):
        external.start_external_browser(Mock(), state)
    assert launch.call_count == int(reason == "startup_crash")
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
    assert profile_path(state, "chrome", "external_cdp").with_suffix(".lock").read_text() == ""


def test_cdp_cleanup_error_does_not_close_browser_or_mask_user_stop(tmp_path, monkeypatch):
    setup = external_setup(tmp_path, monkeypatch)
    setup.browser.new_browser_cdp_session.return_value.send.side_effect = PlaywrightError("synthetic disconnect")
    with pytest.raises(UserStopped, match="synthetic stop"):
        with browser.browser_session(Settings(browser_mode="external_cdp"), Mock()):
            raise UserStopped("synthetic stop")
    setup.context.close.assert_not_called()
    setup.browser.close.assert_not_called()
    setup.runtime.__exit__.assert_called_once()


def test_external_crash_checkpoints_and_reconnect_resumes_without_repeating_success(tmp_path, monkeypatch):
    import app.download as module

    def crash(context, page, staging, number):
        if number == 2:
            context.browser.is_connected.return_value = False
            raise TargetClosedError()
        synthetic_pdf(staging)

    task, context, _, papers, pages, _, guard = batch_setup(tmp_path, monkeypatch, crash)
    setup = external_setup(tmp_path, monkeypatch, existing_context=context)
    monkeypatch.setattr(module, "browser_session", browser.browser_session)
    monkeypatch.setattr(browser, "AccessGuard", Mock(return_value=guard))
    settings = Settings(browser_mode="external_cdp")
    data = tmp_path / "data"
    result = run_download(task, settings, read_input=lambda _: "", data_root=data)
    assert result["counts"] == {"downloaded": 1, "failed": 1, "pending": 3} and len(pages) == 2
    setup.playwright.chromium.connect_over_cdp.assert_called_once()
    setup.context.close.assert_not_called()
    setup.browser.close.assert_not_called()
    _, next_context, _, _, next_pages, _, next_guard = batch_setup(
        tmp_path, monkeypatch, lambda c, p, s, n: synthetic_pdf(s))
    next_browser = MagicMock()
    next_browser.contexts = [next_context]
    next_browser.is_connected.return_value = True
    next_context.browser = next_browser
    setup.playwright.chromium.connect_over_cdp.return_value = next_browser
    monkeypatch.setattr(module, "browser_session", browser.browser_session)
    monkeypatch.setattr(browser, "AccessGuard", Mock(return_value=next_guard))
    result = run_download(task, settings, read_input=lambda _: "", data_root=data)
    assert result["counts"] == {"already_exists": 1, "downloaded": 4}
    assert [page.url for page in next_pages] == [p.detail_url for p in papers[1:]]
    assert len(Library(data).rows) == 5
    assert [Manifest(task).records[p.paper_id]["attempt_count"] for p in papers] == [1, 2, 1, 1, 1]
    assert setup.playwright.chromium.connect_over_cdp.call_count == 2
    setup.playwright.chromium.launch_persistent_context.assert_not_called()
    next_context.close.assert_not_called()
    next_browser.close.assert_not_called()
