import json
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

import pytest
from playwright.sync_api import Error as PlaywrightError

from app import browser
from app.download import promote_file, run_download
from app.download_browser import DownloadAccess, DownloadBrowser
from app.download_store import Library, Manifest, valid_stored_file
from app.models import Settings
from app.session import AuthenticationRecovered, SessionState, has_saved_session, profile_lock, profile_path
from app.status import status_report
from app.utils import AgentError, UserStopped
from tests.test_download import fake_browser
from tests.test_download_selection import sample, saved_task, synthetic_pdf
from tests.test_login import page_with_form


def persistent_setup(monkeypatch, tmp_path, *, backup=True, initialized=None):
    state = tmp_path / "data/browser_state.json"
    state.parent.mkdir()
    if backup:
        state.write_text(json.dumps({"cookies": [], "origins": []}))
    if initialized is None:
        initialized = backup
    if initialized:
        profile_path(state).mkdir()
        (profile_path(state) / ".agent_initialized").touch()
    context, playwright = MagicMock(), MagicMock()
    context.pages = []
    context.storage_state.return_value = {"cookies": [], "origins": []}
    playwright.chromium.executable_path = "/synthetic/ms-playwright/chromium/chrome"
    playwright.chromium.launch_persistent_context.return_value = context
    runtime = MagicMock()
    runtime.__enter__.return_value = playwright
    monkeypatch.setattr(browser, "sync_playwright", lambda: runtime)
    monkeypatch.setattr(browser, "STATE_PATH", state)
    monkeypatch.setattr(browser, "ROOT", tmp_path)
    return state, context, playwright


@pytest.mark.parametrize("downloads", [False, True])
def test_dedicated_persistent_profile_without_backup_injection(monkeypatch, tmp_path, downloads):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path, initialized=False)
    with browser.browser_session(Settings(browser_mode="playwright"), Mock(), load_state=False, accept_downloads=downloads) as (opened, guard):
        assert opened is context and guard.session.state_path == state
    args = playwright.chromium.launch_persistent_context.call_args.kwargs
    assert args["user_data_dir"] == str(tmp_path / "data/cnki_chromium_profile")
    assert "Google/Chrome/Default" not in args["user_data_dir"]
    assert args["accept_downloads"] is downloads and args["headless"] is False
    assert not {"channel", "executable_path", "args", "ignore_default_args", "storage_state"} & args.keys()
    context.set_storage_state.assert_not_called()
    playwright.chromium.launch.assert_not_called()
    context.new_context.assert_not_called()
    context.close.assert_called_once()
    assert profile_path(state).stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("backup", [False, True])
def test_existing_profile_is_reused_without_overwriting_it(monkeypatch, tmp_path, backup):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path, backup=backup, initialized=True)
    assert has_saved_session(state)
    with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
        pass
    context.set_storage_state.assert_not_called()
    assert playwright.chromium.launch_persistent_context.call_args.kwargs["user_data_dir"] == str(profile_path(state))


def test_first_login_can_initialize_empty_profile(monkeypatch, tmp_path):
    state, context, _ = persistent_setup(monkeypatch, tmp_path, backup=False)
    with browser.browser_session(Settings(browser_mode="playwright"), Mock(), load_state=False):
        pass
    assert has_saved_session(state)
    context.set_storage_state.assert_not_called()


def test_profile_closes_normally_after_error(monkeypatch, tmp_path):
    _, context, _ = persistent_setup(monkeypatch, tmp_path)
    with pytest.raises(UserStopped):
        with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
            raise UserStopped("synthetic stop")
    context.close.assert_called_once()


def test_profile_launch_failure_never_uses_another_profile(monkeypatch, tmp_path):
    _, context, playwright = persistent_setup(monkeypatch, tmp_path)
    playwright.chromium.launch_persistent_context.side_effect = PlaywrightError("synthetic launch failure")
    with pytest.raises(AgentError, match="could not start"):
        with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
            pytest.fail("A failed persistent launch cannot yield a temporary context")
    playwright.chromium.launch.assert_not_called()
    context.new_context.assert_not_called()


def test_profile_lock_refuses_simultaneous_commands(tmp_path):
    state = tmp_path / "browser_state.json"
    with profile_lock(state):
        with pytest.raises(AgentError, match="already in use"):
            with profile_lock(state):
                pytest.fail("Must not open a second profile")
    with profile_lock(state):
        pass


def test_successful_browser_operation_refreshes_backup(monkeypatch, tmp_path):
    state, context, _ = persistent_setup(monkeypatch, tmp_path)
    page, _ = page_with_form(institution=True)
    context.pages = [page]
    with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
        pass
    context.storage_state.assert_called_once_with(indexed_db=True)
    status = json.loads((state.parent / "session_status.json").read_text())
    assert status["institutional_access"] == "valid" and status["last_successful_access"]


def recovery_setup(tmp_path, *, fresh_institution=True):
    old, _ = page_with_form(form=False)
    old.url = "https://sso.example.invalid/login?ticket=synthetic-private"
    fresh, _ = page_with_form(institution=fresh_institution)
    context = Mock()
    context.pages = [old]
    context.storage_state.return_value = {"cookies": [], "origins": []}
    def new_page():
        context.pages.append(fresh)
        return fresh
    context.new_page.side_effect = new_page
    state = tmp_path / "browser_state.json"
    state.write_text('{"synthetic_previous_backup":true}')
    session = SessionState(context, state)
    guard = browser.AccessGuard(context, Mock(), settings=Settings(timeout_ms=1000), session=session)
    return context, old, fresh, guard, state


def test_manual_authentication_saves_backup_and_retires_only_stale_route(tmp_path, monkeypatch, capsys):
    context, old, fresh, guard, state = recovery_setup(tmp_path)
    monkeypatch.setattr(browser, "search_entry", lambda settings: "https://kns.cnki.net/starter/advanced")
    prompts = []
    guard.recover_authentication(old, lambda prompt: prompts.append(prompt) or "")
    assert len(prompts) == 1
    fresh.goto.assert_called_once_with("https://kns.cnki.net/starter/advanced", wait_until="domcontentloaded")
    context.storage_state.assert_called_once_with(indexed_db=True)
    assert json.loads(state.read_text()) == {"cookies": [], "origins": []}
    info = json.loads((tmp_path / "session_status.json").read_text())
    assert info["institutional_access"] == "valid" and info["last_successful_authentication"]
    assert guard.reason(old) is None
    old.url = "https://sso.example.invalid/login?ticket=synthetic-new"
    assert "authentication" in guard.reason(old)
    assert "synthetic-private" not in capsys.readouterr().out
    context.close.assert_not_called()


def test_stale_institutional_tab_cannot_prove_recovery(tmp_path, monkeypatch):
    context, old, fresh, guard, state = recovery_setup(tmp_path)
    cached, _ = page_with_form(institution=True)
    context.pages.append(cached)
    fresh.url = "https://sso.example.invalid/login"
    monkeypatch.setattr(browser, "search_entry", lambda settings: "https://kns.cnki.net/starter/advanced")
    answers = iter(["", "q"])
    with pytest.raises(UserStopped):
        guard.recover_authentication(old, lambda _: next(answers))
    context.storage_state.assert_not_called()
    assert json.loads(state.read_text()) == {"synthetic_previous_backup": True}
    assert status_report(tmp_path / "searches", tmp_path, state)["Institutional access"] == "expired"


def test_recovery_survives_original_auth_tab_closing(tmp_path, monkeypatch):
    context, old, fresh, guard, _ = recovery_setup(tmp_path)
    monkeypatch.setattr(browser, "search_entry", lambda settings: "https://kns.cnki.net/starter/advanced")
    def complete(_):
        old.is_closed.return_value = True
        return ""
    guard.recover_authentication(old, complete)
    context.storage_state.assert_called_once()
    context.close.assert_not_called()


@pytest.mark.parametrize("force", [False, True])
def test_login_already_authenticated_and_force(monkeypatch, tmp_path, capsys, force):
    page, _ = page_with_form(institution=True)
    context = Mock()
    context.new_page.return_value = page
    context.pages = [page]
    context.storage_state.return_value = {"cookies": [], "origins": []}
    guard = browser.AccessGuard(context, Mock())
    @contextmanager
    def session(*args, **kwargs):
        yield context, guard
    monkeypatch.setattr(browser, "browser_session", session)
    monkeypatch.setattr(browser, "STATE_PATH", tmp_path / "browser_state.json")
    monkeypatch.setattr(browser, "ENTRY_PATH", tmp_path / "search_entry.json")
    read = Mock(return_value="SAVE")
    monkeypatch.setattr("builtins.input", read)
    browser.login(Settings(browser_mode="playwright"), Mock(), force=force)
    assert read.call_count == int(force)
    output = capsys.readouterr().out
    assert ("CNKI institutional session is already available." in output) is (not force)
    context.storage_state.assert_called_once_with(indexed_db=True)


def test_personal_login_button_is_not_expiry_evidence():
    page, _ = page_with_form(institution=True)
    guard = browser.AccessGuard(Mock(), Mock())
    assert guard.reason(page) is None
    assert guard.institutional_ready(page)
    # Public detail download links do not establish institutional access.
    public, _ = page_with_form(institution=False)
    assert guard.reason(public) is None and not guard.institutional_ready(public)


def test_new_session_status_contains_no_authentication_data(tmp_path):
    state = tmp_path / "browser_state.json"
    context = Mock()
    context.storage_state.return_value = {"cookies": [{"name": "synthetic", "value": "not-a-real-credential"}], "origins": []}
    SessionState(context, state).record(institutional=True, authentication=True)
    metadata = (tmp_path / "session_status.json").read_text()
    assert "not-a-real-credential" not in metadata and "cookies" not in metadata
    assert state.stat().st_mode & 0o777 == 0o600
    profile_path(state).mkdir()
    report = status_report(tmp_path / "searches", tmp_path, state)
    assert report["Persistent CNKI profile"] == "found" and report["browser_state backup"] == "found"
    assert report["Institutional access"] == "valid" and report["Last successful authentication"] != "NA"


def test_public_access_does_not_extend_old_institutional_evidence(tmp_path):
    from datetime import datetime, timedelta, timezone
    state = tmp_path / "browser_state.json"
    context = Mock()
    context.storage_state.return_value = {"cookies": [], "origins": []}
    session = SessionState(context, state)
    session.record(institutional=True, authentication=True)
    data = json.loads(session.path.read_text())
    data["institutional_checked_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    session.path.write_text(json.dumps(data))
    session.record()
    report = status_report(tmp_path / "searches", tmp_path, state)
    assert report["Institutional access"] == "unknown"
    assert report["Last successful access"] != "NA"


def test_current_paper_retries_once_and_successful_second_pdf_is_reused(tmp_path, monkeypatch):
    import app.download as module
    first, second = sample("First paper"), sample("Already downloaded")
    task = saved_task(tmp_path / "task", [first, second])
    data = tmp_path / "data"
    previous = promote_file(second, task, synthetic_pdf(tmp_path / "stage"), Manifest(task), Library(data))
    downloader, startup = fake_browser(monkeypatch)
    original_open = downloader.open.side_effect
    access_holder = []
    def factory(context, access, settings, logger):
        access_holder.append(access)
        return downloader
    monkeypatch.setattr(module, "DownloadBrowser", factory)
    calls = []
    def open_paper(paper):
        calls.append(paper.paper_id)
        if len(calls) == 1:
            access_holder[0].on_pause("CNKI/university authentication page")
            raise AuthenticationRecovered("synthetic verified authentication")
        return original_open(paper)
    downloader.open.side_effect = open_paper
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert calls == [first.paper_id, first.paper_id]
    assert result["counts"] == {"downloaded": 1, "already_exists": 1}
    assert startup.call_count == 1 and downloader.save.call_count == 1
    access_holder[0].guard.session.record.assert_called_once_with(institutional=True)
    rows = Manifest(task).records
    assert rows[first.paper_id]["attempt_count"] == 2
    assert rows[second.paper_id]["local_file_path"] == previous["local_file_path"]
    assert rows[second.paper_id]["sha256"] == previous["sha256"] and valid_stored_file(rows[second.paper_id])


def test_repeated_authentication_stops_with_manual_status_not_failed(tmp_path, monkeypatch):
    import app.download as module
    task = saved_task(tmp_path / "task", [sample()])
    downloader, startup = fake_browser(monkeypatch)
    def factory(context, access, settings, logger):
        def open_paper(paper):
            access.on_pause("CNKI/university authentication page")
            raise AuthenticationRecovered("synthetic restored authentication")
        downloader.open.side_effect = open_paper
        return downloader
    monkeypatch.setattr(module, "DownloadBrowser", factory)
    with pytest.raises(UserStopped, match="one permitted retry"):
        run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert downloader.open.call_count == 2 and startup.call_count == 1
    assert Manifest(task).records[sample().paper_id]["download_status"] == "manual_action_required"
    downloader.save.assert_not_called()


def test_auth_recovery_after_download_wait_error_is_not_ordinary_failure(tmp_path, monkeypatch):
    import app.download_browser as module
    from unittest.mock import PropertyMock
    context, page, access, entry = (MagicMock() for _ in range(4))
    context.pages = [page]
    page.url = "https://kns.cnki.net/test"
    monkeypatch.setattr(module, "current_entry", lambda page: ("pdf", entry))
    type(page.expect_download.return_value.__enter__.return_value).value = PropertyMock(side_effect=PlaywrightError("TargetClosedError"))
    access.check_all.side_effect = [None, AuthenticationRecovered("restored")]
    with pytest.raises(AuthenticationRecovered):
        DownloadBrowser(context, access, Settings(), Mock()).save(page, "pdf", tmp_path / "stage")
    assert {call.args[0] for call in page.remove_listener.call_args_list} == {"popup", "download"}
    context.close.assert_not_called()


def test_closed_detail_checks_remaining_authentication_tab():
    context, guard, detail, auth = (MagicMock() for _ in range(4))
    detail.is_closed.return_value = True
    auth.is_closed.return_value = False
    context.pages = [auth]
    guard.reason.return_value = "CNKI/university authentication page"
    access = DownloadAccess(context, guard, Mock(), Mock(), lambda _: "")
    with pytest.raises(AuthenticationRecovered):
        access.check(detail)
    guard.recover_authentication.assert_called_once_with(auth, read_input=access.read_input)


def test_login_force_cli_flag():
    from agent import build_parser
    assert build_parser().parse_args(["login", "--force"]).force is True


def test_navigation_restores_requested_page_after_authentication():
    page, guard = Mock(), Mock()
    page.url = "https://kns.cnki.net/starter/advanced"
    guard.check.side_effect = [None, True, None]
    browser.navigate(page, page.url, guard, Mock())
    assert page.goto.call_count == 2
    assert all(call.args[0] == page.url for call in page.goto.call_args_list)


def test_auth_recovery_keeps_already_received_valid_bytes(tmp_path, monkeypatch):
    import app.download as module
    task = saved_task(tmp_path / "task", [sample()])
    downloader, _ = fake_browser(monkeypatch)
    def factory(context, access, settings, logger):
        def save(page, kind, staging):
            synthetic_pdf(staging)
            access.on_pause("CNKI/university authentication page")
            raise AuthenticationRecovered("synthetic verified recovery after complete transfer")
        downloader.save.side_effect = save
        return downloader
    monkeypatch.setattr(module, "DownloadBrowser", factory)
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == {"downloaded": 1}
    assert downloader.open.call_count == downloader.save.call_count == 1
