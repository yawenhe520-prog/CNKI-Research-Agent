import fcntl
import json
import logging
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright._impl._errors import TargetClosedError

from app import browser
from app.download import run_download
from app.download_diagnostics import BrowserLifecycle, download_error_message, log_download_failure
from app.download_store import Manifest
from app.models import Settings
from app.session import PROFILE_BUSY, pid_alive, profile_lock, profile_ownership, profile_path
from app.utils import AgentError
from tests.test_download_lifecycle import batch_setup, lifecycle_context
from tests.test_download_selection import synthetic_pdf
from tests.test_session import persistent_setup


def lock_child(state):
    script = (
        "import sys\nfrom pathlib import Path\nfrom app.session import profile_lock\n"
        "with profile_lock(Path(sys.argv[1])):\n"
        " print('locked', flush=True)\n sys.stdin.read(1)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script, str(state)], text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert child.stdout.readline().strip() == "locked"
    return child


def test_profile_lock_blocks_another_agent_process_and_releases(tmp_path):
    state = tmp_path / "browser_state.json"
    child = lock_child(state)
    try:
        ownership = profile_ownership(state)
        assert ownership["profile_owner_pid"] == child.pid and ownership["another_agent_detected"]
        with pytest.raises(AgentError, match="CNKI persistent profile is already in use"):
            with profile_lock(state):
                pytest.fail("Second Agent must not use the profile")
    finally:
        child.communicate("x", timeout=5)
    assert child.returncode == 0
    with profile_lock(state):
        assert profile_ownership(state)["profile_owner_pid"] == os.getpid()
    assert profile_path(state).with_suffix(".lock").read_text() == ""


def test_stale_lock_checks_dead_owner_then_recovers(tmp_path):
    state = tmp_path / "browser_state.json"
    child = lock_child(state)
    child.terminate()
    child.communicate(timeout=5)
    assert not pid_alive(child.pid)
    assert profile_ownership(state)["profile_owner_pid"] == child.pid
    lock = profile_path(state).with_suffix(".lock")
    inode = lock.stat().st_ino
    with profile_lock(state):
        assert profile_ownership(state)["profile_owner_pid"] == os.getpid()
        assert lock.stat().st_ino == inode  # No unlink/recreate race.
    assert lock.read_text() == ""


def test_live_pid_metadata_is_not_cleared_even_if_kernel_lock_is_free(tmp_path):
    lock = tmp_path / "cnki_chromium_profile.lock"
    value = json.dumps({"pid": os.getpid()})
    lock.write_text(value)
    with pytest.raises(AgentError, match="already in use"):
        with profile_lock(tmp_path / "browser_state.json"):
            pytest.fail("Do not discard a live PID")
    assert lock.read_text() == value


def test_legacy_agent_lock_still_prevents_second_instance(tmp_path):
    with (tmp_path / "cnki_profile.lock").open("a") as old:
        fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(AgentError, match="already in use"):
            with profile_lock(tmp_path / "browser_state.json", browser_engine="chrome"):
                pytest.fail("An older running Agent still owns the profile")


def test_live_chrome_singleton_prevents_launch_even_without_agent_lock(tmp_path, monkeypatch):
    state, _, playwright = persistent_setup(monkeypatch, tmp_path)
    profile_path(state).mkdir(exist_ok=True)
    (profile_path(state) / "SingletonLock").symlink_to(f"synthetic-host-{os.getpid()}")
    with pytest.raises(AgentError) as error:
        with browser.browser_session(Settings(browser_mode="playwright"), Mock()):
            pytest.fail("Surviving Chrome must not compete with a second launch")
    assert str(error.value) == PROFILE_BUSY
    playwright.chromium.launch_persistent_context.assert_not_called()


def test_dead_chrome_singleton_is_left_for_chrome_to_clean(tmp_path):
    state = tmp_path / "browser_state.json"
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=5)
    profile_path(state).mkdir()
    singleton = profile_path(state) / "SingletonLock"
    singleton.symlink_to(f"synthetic-host-{child.pid}")
    with profile_lock(state):
        assert singleton.is_symlink() and not profile_ownership(state)["browser_pid_alive"]


@pytest.mark.parametrize("target_retry", [False, True])
def test_sdk_persistent_launch_once_for_five_papers_including_failure(tmp_path, monkeypatch, target_retry):
    import app.download as module

    def action(context, page, staging, number):
        if number == 1:
            if target_retry:
                page.close()
                raise TargetClosedError()
            raise PlaywrightError("synthetic ordinary failure")
        synthetic_pdf(staging)

    task, context, _, _, pages, _, guard = batch_setup(tmp_path, monkeypatch, action)
    state, _, playwright = persistent_setup(monkeypatch, tmp_path)
    playwright.chromium.launch_persistent_context.return_value = context
    context.storage_state.return_value = {"cookies": [], "origins": []}
    monkeypatch.setattr(module, "browser_session", browser.browser_session)
    monkeypatch.setattr(browser, "AccessGuard", Mock(return_value=guard))
    result = run_download(task, Settings(browser_mode="playwright"), read_input=lambda _: "", data_root=tmp_path / "data")
    playwright.chromium.launch_persistent_context.assert_called_once()
    context.close.assert_called_once()
    assert len(set(pages)) == (6 if target_retry else 5)
    assert result["counts"] == ({"downloaded": 5} if target_retry else {"failed": 1, "downloaded": 4})
    assert profile_path(state).with_suffix(".lock").read_text() == ""
    log = (task / "download.log").read_text()
    assert log.count("Persistent context launch requested once") == 1
    assert log.count("Agent requesting context.close at command exit") == 1


def test_previously_failed_but_unattempted_records_are_pending_after_disconnect(tmp_path, monkeypatch, capsys):
    def action(context, page, staging, number):
        context.close()
        raise TargetClosedError()

    task, _, _, papers, pages, _, _ = batch_setup(tmp_path, monkeypatch, action)
    manifest = Manifest(task)
    for paper in papers:
        manifest.update(paper, selected=True, download_status="failed", download_error="synthetic older failure", attempt_count=1)
    result = run_download(task, Settings(browser_mode="playwright"), read_input=lambda _: "", data_root=tmp_path / "data")
    assert result["counts"] == {"failed": 1, "pending": 4} and len(pages) == 1
    rows = Manifest(task).records
    assert rows[papers[0].paper_id]["attempt_count"] == 2
    assert all(rows[p.paper_id]["attempt_count"] == 1 and rows[p.paper_id]["download_error"] is None for p in papers[1:])
    assert "Failed: 1" in capsys.readouterr().out


def test_browser_startup_failure_leaves_all_papers_unattempted(tmp_path, monkeypatch):
    import app.download as module
    task, _, _, papers, pages, _, _ = batch_setup(tmp_path, monkeypatch, lambda *args: None)
    startup = Mock(side_effect=AgentError(PROFILE_BUSY))
    monkeypatch.setattr(module, "browser_session", startup)
    with pytest.raises(AgentError, match="already in use"):
        run_download(task, Settings(), read_input=lambda _: "", data_root=tmp_path / "data")
    startup.assert_called_once()
    rows = Manifest(task).records
    assert all(row["download_status"] == "pending" and row["attempt_count"] == 0 for row in rows.values())
    assert len(rows) == 5 and pages == []


def test_disconnect_diagnostics_distinguish_external_close_and_requested_shutdown(tmp_path, caplog):
    context, page = lifecycle_context()
    state = tmp_path / "browser_state.json"
    profile_path(state).mkdir()
    (profile_path(state) / "SingletonLock").symlink_to(f"synthetic-host-{os.getpid()}")
    # Synthetic ownership metadata, not a real Chrome process.
    profile_path(state).with_suffix(".lock").write_text(json.dumps({"pid": os.getpid()}))
    logger = logging.getLogger("synthetic_lifecycle")
    with caplog.at_level(logging.INFO):
        lifecycle = BrowserLifecycle(context, state, logger)
        lifecycle.paper_index = 1
        context.close()
        assert lifecycle.context_closed and not lifecycle.shutdown_requested
        lifecycle.request_shutdown()
    assert "'agent_requested_shutdown': False" in caplog.text
    assert "Agent requesting context.close at command exit" in caplog.text
    snapshot = lifecycle.snapshot()
    assert snapshot["browser_pid"] == os.getpid() and snapshot["current_paper_index"] == 1
    assert snapshot["browser_exit_code"] is None and snapshot["browser_exit_signal"] is None


def test_repeated_playwright_launch_logs_are_not_reported_as_new_launches(tmp_path, caplog):
    context, page = lifecycle_context()
    page.url = "https://kns.cnki.net/test"
    logger = logging.getLogger("synthetic_repeated_browser_log")
    lifecycle = BrowserLifecycle(context, tmp_path / "browser_state.json", logger)
    chrome_log = ("\nBrowser logs:\n<launching> synthetic Chrome\n<launched> pid=12345\n"
                  "[pid=12345][err] Trying to load the allocator multiple times\n"
                  "[pid=12345][err] DEPRECATED_ENDPOINT\n"
                  "[pid=12345] <process did exit: exitCode=null, signal=SIGTERM>\n")
    try:
        try:
            raise TargetClosedError("synthetic closure" + chrome_log)
        except PlaywrightError:
            raise TargetClosedError("Locator.all: synthetic closure" + chrome_log) from None
    except PlaywrightError as exc:
        log_download_failure(logger, exc, stage="wait for download event", context=context, page=page)
        assert "<launching>" not in download_error_message(exc)
    assert caplog.text.count("<launching>") == 1
    assert "DEPRECATED_ENDPOINT" in caplog.text and "allocator" in caplog.text
    assert lifecycle.browser_pid == 12345 and lifecycle.exit_signal == "SIGTERM"
