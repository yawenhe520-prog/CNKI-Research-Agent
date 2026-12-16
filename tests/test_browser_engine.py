import json
import logging
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright._impl._errors import TargetClosedError
from pydantic import ValidationError

import agent
from app import browser
from app.download import run_download
from app.download_diagnostics import BrowserLifecycle, log_download_failure
from app.download_store import Library, Manifest, valid_stored_file
from app.models import Settings
from app.session import SessionState, backup_path, has_saved_session, profile_lock, profile_path
from app.status import status_report
from app.utils import AgentError, load_settings
from tests.test_download_lifecycle import batch_setup, lifecycle_context
from tests.test_download_selection import synthetic_pdf
from tests.test_login import page_with_form
from tests.test_session import persistent_setup


def test_default_configuration_uses_managed_chromium():
    assert Settings().browser_engine == "chromium"
    assert load_settings().browser_engine == "chromium"
    assert Settings(browser_engine="chrome").browser_engine == "chrome"
    assert Settings(browser_channel="chrome").browser_engine == "chrome"
    with pytest.raises(ValidationError):
        Settings(browser_engine="unsupported")


@pytest.mark.parametrize("command", ["login", "search", "review", "download", "status"])
def test_browser_override_is_available_for_all_browser_commands(command):
    assert agent.build_parser().parse_args([command, "--browser", "chrome"]).browser == "chrome"


@pytest.mark.parametrize("configured,override,expected", [
    ("chromium", None, "chromium"), ("chrome", None, "chrome"),
    ("chrome", "chromium", "chromium"), ("chromium", "chrome", "chrome"),
])
def test_login_cli_respects_config_and_explicit_override(monkeypatch, configured, override, expected):
    monkeypatch.setattr(agent, "setup_logging", Mock())
    monkeypatch.setattr(agent, "load_settings", lambda: Settings(browser_engine=configured))
    login = Mock()
    monkeypatch.setattr(agent, "login", login)
    assert agent.main(["login"] + (["--browser", override] if override else [])) == 0
    assert login.call_args.args[0].browser_engine == expected


def test_download_and_status_cli_use_selected_engine(tmp_path, monkeypatch):
    import app.download as download
    import app.review as review
    import app.status as status
    monkeypatch.setattr(agent, "setup_logging", Mock())
    monkeypatch.setattr(agent, "load_settings", lambda: Settings(browser_mode="playwright"))
    monkeypatch.setattr(review, "resolve_task", Mock(return_value=tmp_path))
    run = Mock(return_value={"status": "completed"})
    report = Mock()
    monkeypatch.setattr(download, "run_download", run)
    monkeypatch.setattr(status, "print_status", report)
    assert agent.main(["download", "--browser", "chrome", "--search-id", "synthetic"]) == 0
    assert run.call_args.args[1].browser_engine == "chrome"
    assert agent.main(["status", "--browser", "chrome"]) == 0
    report.assert_called_once_with("chrome", "playwright")


def test_chromium_startup_does_not_migrate_chrome_profile_or_backup(tmp_path, monkeypatch):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path, initialized=False)
    chrome_profile = profile_path(state, "chrome")
    chrome_profile.mkdir()
    (chrome_profile / ".agent_initialized").touch()
    old_file = chrome_profile / "synthetic-profile-data"
    old_file.write_bytes(b"synthetic old profile")
    previous_backup = state.read_bytes()
    assert has_saved_session(state, "chrome") and not has_saved_session(state)
    with browser.browser_session(Settings(browser_mode="playwright"), Mock(), load_state=False):
        assert has_saved_session(state)
    assert old_file.read_bytes() == b"synthetic old profile"
    assert state.read_bytes() == previous_backup
    context.set_storage_state.assert_not_called()
    assert playwright.chromium.launch_persistent_context.call_args.kwargs["user_data_dir"] != str(chrome_profile)


def test_explicit_chrome_fallback_uses_separate_profile_and_channel(tmp_path, monkeypatch):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path)
    with browser.browser_session(Settings(browser_mode="playwright", browser_engine="chrome"), Mock(), load_state=False) as (_, guard):
        assert guard.session.state_path == state.parent / "chrome_browser_state.json"
    options = playwright.chromium.launch_persistent_context.call_args.kwargs
    assert options["user_data_dir"] == str(profile_path(state, "chrome"))
    assert options["channel"] == "chrome" and "args" not in options
    assert profile_path(state) != profile_path(state, "chrome")
    context.set_storage_state.assert_not_called()


def test_chrome_profile_lock_does_not_block_isolated_chromium(tmp_path):
    state = tmp_path / "browser_state.json"
    with profile_lock(state, browser_engine="chrome"):
        with profile_lock(state, browser_engine="chromium"):
            assert profile_path(state).with_suffix(".lock").is_file()
            assert profile_path(state, "chrome").with_suffix(".lock").is_file()


def test_missing_managed_browser_reports_install_command_without_fallback(tmp_path, monkeypatch):
    _, _, playwright = persistent_setup(monkeypatch, tmp_path)
    playwright.chromium.launch_persistent_context.side_effect = PlaywrightError("Executable doesn't exist at synthetic path")
    with pytest.raises(AgentError, match="python -m playwright install chromium"):
        with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
            pytest.fail("Missing browser must not yield a context")
    playwright.chromium.launch_persistent_context.assert_called_once()
    playwright.chromium.launch.assert_not_called()


def test_manual_chromium_login_saves_state_and_next_login_reuses_profile(tmp_path, monkeypatch):
    state, context, playwright = persistent_setup(monkeypatch, tmp_path, backup=False)
    monkeypatch.setattr(browser, "ENTRY_PATH", state.parent / "search_entry.json")
    page, _ = page_with_form(institution=True)
    context.pages = [page]
    context.new_page.return_value = page
    confirm = Mock(return_value="SAVE")
    monkeypatch.setattr("builtins.input", confirm)
    browser.login(Settings(browser_mode="playwright"), Mock(), force=True)
    confirm.assert_called_once()
    report = status_report(tmp_path / "searches", state.parent, state)
    assert report["Browser engine"] == "chromium" and report["Persistent profile"] == "found"
    assert report["Institutional access"] == "valid" and report["Last successful authentication"] != "NA"
    browser.login(Settings(browser_mode="playwright"), Mock())
    confirm.assert_called_once()  # Existing institutional access does not prompt again.
    assert playwright.chromium.launch_persistent_context.call_count == 2  # Separate commands.
    assert all(call.kwargs["user_data_dir"] == str(profile_path(state))
               for call in playwright.chromium.launch_persistent_context.call_args_list)
    context.set_storage_state.assert_not_called()


@pytest.mark.parametrize("old_engine", [None, "chrome"])
def test_old_chrome_access_evidence_cannot_authenticate_chromium(tmp_path, old_engine):
    state = tmp_path / "browser_state.json"
    state.write_text("{}")
    data = {"status": "valid", "checked_at": datetime.now(timezone.utc).isoformat(),
            "last_successful_authentication": "synthetic previous authentication",
            "state_mtime_ns": state.stat().st_mtime_ns}
    if old_engine:
        data["browser_engine"] = old_engine
    for name in ("session_status.json", "download_session.json"):
        (tmp_path / name).write_text(json.dumps(data))
    report = status_report(tmp_path / "searches", tmp_path, state)
    assert report["Institutional access"] == "unknown"
    assert report["Last successful authentication"] == "NA"


def test_chrome_state_updates_do_not_overwrite_chromium_evidence(tmp_path):
    state = tmp_path / "browser_state.json"
    context = Mock()
    context.storage_state.return_value = {"cookies": [], "origins": []}
    chromium = SessionState(context, state)
    chromium.record(institutional=True, authentication=True)
    original_backup, original_status = state.read_bytes(), chromium.path.read_bytes()
    chrome = SessionState(context, state, "chrome")
    chrome.record(institutional=True, authentication=True)
    chrome.record(expired=True)
    assert state.read_bytes() == original_backup and chromium.path.read_bytes() == original_status
    assert backup_path(state, "chrome").is_file()
    assert status_report(tmp_path / "searches", tmp_path, state)["Institutional access"] == "valid"
    assert status_report(tmp_path / "searches", tmp_path, state, "chrome")["Institutional access"] == "expired"


def test_crash_diagnostics_include_engine_executable_profile_and_paper(tmp_path, caplog):
    context, page = lifecycle_context()
    page.url = "https://kns.cnki.net/test?token=synthetic-private-value"
    logger = logging.getLogger("synthetic_chromium_crash")
    lifecycle = BrowserLifecycle(context, tmp_path / "browser_state.json", logger,
                                 executable_path="/synthetic/ms-playwright/chromium/chrome")
    lifecycle.paper_index, lifecycle.paper_id, lifecycle.paper_title = 1, "synthetic-id", "Synthetic paper"
    error = TargetClosedError("synthetic crash\nBrowser logs:\n"
                              "<launching> /synthetic/managed Chrome --user-data-dir=synthetic\n"
                              "<launched> pid=12345\n"
                              "[pid=12345][err] DEPRECATED_ENDPOINT\n"
                              "[pid=12345] <process did exit: exitCode=null, signal=SIGABRT>\n")
    log_download_failure(logger, error, stage="wait for download event", context=context, page=page)
    snapshot = lifecycle.snapshot()
    assert snapshot["browser_engine"] == "chromium"
    assert snapshot["executable_path"] == "/synthetic/managed Chrome"
    assert snapshot["profile_directory"] == str(tmp_path / "cnki_chromium_profile")
    assert snapshot["current_paper_title"] == "Synthetic paper" and snapshot["current_paper_id"] == "synthetic-id"
    assert snapshot["browser_pid"] == 12345 and snapshot["browser_exit_signal"] == "SIGABRT"
    assert snapshot["current_url"] == "https://kns.cnki.net/test"
    assert "synthetic-private-value" not in caplog.text and "DEPRECATED_ENDPOINT" in caplog.text


def test_resume_after_browser_crash_reuses_downloaded_and_retries_failed_pending(tmp_path, monkeypatch):
    def crash(context, page, staging, number):
        if number == 2:
            context.close()
            raise TargetClosedError()
        synthetic_pdf(staging)

    task, _, _, papers, pages, startup, _ = batch_setup(tmp_path, monkeypatch, crash)
    data = tmp_path / "data"
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert result["counts"] == {"downloaded": 1, "failed": 1, "pending": 3}
    assert len(pages) == 2
    startup.assert_called_once()
    before = Manifest(task).records[papers[0].paper_id]
    _, _, _, _, resumed_pages, resumed_startup, _ = batch_setup(
        tmp_path, monkeypatch, lambda context, page, staging, number: synthetic_pdf(staging))
    result = run_download(task, Settings(), read_input=lambda _: "", data_root=data)
    assert result["status"] == "completed" and result["counts"] == {"already_exists": 1, "downloaded": 4}
    assert [page.url for page in resumed_pages] == [paper.detail_url for paper in papers[1:]]
    resumed_startup.assert_called_once()
    after = Manifest(task).records
    assert [after[p.paper_id]["attempt_count"] for p in papers] == [1, 2, 1, 1, 1]
    assert all(valid_stored_file(row) for row in after.values())
    assert after[papers[0].paper_id]["local_file_path"] == before["local_file_path"]
    assert len(Library(data).rows) == 5
