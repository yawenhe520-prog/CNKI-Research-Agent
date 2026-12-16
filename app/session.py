"""Private, dedicated CNKI profile and non-secret access observations."""
import fcntl
import json
import os
from contextlib import ExitStack, contextmanager
from datetime import datetime

from app.utils import AgentError, STATE_PATH, write_private_json


def profile_path(state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    if browser_mode == "external_cdp":
        return state_path.parent / "cnki_cdp_profile"
    return state_path.parent / ("cnki_chromium_profile" if browser_engine == "chromium" else "cnki_browser_profile")


def has_saved_session(state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    return (profile_path(state_path, browser_engine, browser_mode) / ".agent_initialized").is_file()


def backup_path(state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    if browser_mode == "external_cdp":
        return state_path.parent / "cdp_browser_state.json"
    return state_path if browser_engine == "chromium" else state_path.parent / "chrome_browser_state.json"


def session_status_path(state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    if browser_mode == "external_cdp":
        return state_path.parent / "cdp_session_status.json"
    return state_path.parent / ("session_status.json" if browser_engine == "chromium" else "chrome_session_status.json")


PROFILE_BUSY = "CNKI persistent profile is already in use.\nClose the existing Agent browser or process and retry."


def pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def profile_ownership(state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    lock = profile_path(state_path, browser_engine, browser_mode).with_suffix(".lock")
    owner = None
    try:
        metadata = json.loads(lock.read_text())
        owner = metadata.get("pid") if isinstance(metadata, dict) else metadata
        if not isinstance(owner, int) or isinstance(owner, bool) or owner <= 0:
            owner = None
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    browser_pid = None
    singleton = profile_path(state_path, browser_engine, browser_mode) / "SingletonLock"
    if singleton.is_symlink():
        try:
            browser_pid = int(str(singleton.readlink()).rsplit("-", 1)[-1])
        except (ValueError, FileNotFoundError):
            pass
    return {"profile_lock_exists": lock.exists(), "profile_owner_pid": owner,
            "profile_owner_alive": pid_alive(owner), "browser_pid": browser_pid,
            "browser_pid_alive": pid_alive(browser_pid),
            "another_agent_detected": owner != os.getpid() and pid_alive(owner)}


@contextmanager
def profile_lock(state_path=STATE_PATH, logger=None, *, browser_engine="chromium", browser_mode="playwright"):
    root = state_path.parent
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as locks:
        # Keep the legacy lock too so an already-running older Agent is excluded.
        primary_name = profile_path(state_path, browser_engine, browser_mode).with_suffix(".lock").name
        names = (primary_name, "cnki_profile.lock") if browser_engine == "chrome" and browser_mode == "playwright" else (primary_name,)
        for name in names:
            stream = locks.enter_context((root / name).open("a+"))
            os.fchmod(stream.fileno(), 0o600)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if logger:
                    logger.error("Profile lock busy; engine=%s; %s", browser_engine, profile_ownership(state_path, browser_engine, browser_mode))
                raise AgentError(PROFILE_BUSY) from None
            locks.callback(fcntl.flock, stream, fcntl.LOCK_UN)
            if name == primary_name:
                owner_stream = stream
        ownership = profile_ownership(state_path, browser_engine, browser_mode)
        # A surviving Chrome can outlive its Agent (and thus its flock).
        if ownership["profile_owner_alive"] or browser_mode == "playwright" and ownership["browser_pid_alive"]:
            if logger:
                logger.error("Profile occupied before launch: %s", ownership)
            raise AgentError(PROFILE_BUSY)
        if logger:
            logger.info("Profile lock acquired; agent_pid=%s; previous ownership=%s", os.getpid(), ownership)
        owner_stream.seek(0)
        owner_stream.truncate()
        json.dump({"pid": os.getpid(), "started_at": datetime.now().astimezone().isoformat(timespec="seconds")}, owner_stream)
        owner_stream.flush()
        os.fsync(owner_stream.fileno())
        try:
            yield
        finally:
            # Do not unlink a flock file: another waiter could lock a new inode.
            owner_stream.seek(0)
            owner_stream.truncate()
            owner_stream.flush()
            os.fsync(owner_stream.fileno())
            if logger:
                logger.info("Profile lock released; agent_pid=%s", os.getpid())


class SessionState:
    def __init__(self, context, state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
        self.context, self.browser_engine, self.browser_mode = context, browser_engine, browser_mode
        self.state_path = backup_path(state_path, browser_engine, browser_mode)
        self.path = session_status_path(state_path, browser_engine, browser_mode)
        self.profile = profile_path(state_path, browser_engine, browser_mode)

    def record(self, *, expired=False, institutional=False, authentication=False):
        data = json.loads(self.path.read_text()) if self.path.is_file() else {}
        if data.get("browser_engine") != self.browser_engine or data.get("browser_mode", "playwright") != self.browser_mode:
            data = {}
        data.update(browser_engine=self.browser_engine, browser_mode=self.browser_mode, profile_directory=str(self.profile))
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        if expired:
            data["institutional_access"] = "expired"
        else:
            write_private_json(self.state_path, self.context.storage_state(indexed_db=True))
            data["last_successful_access"] = timestamp
            if institutional:
                data["institutional_access"] = "valid"
            if authentication:
                data["last_successful_authentication"] = timestamp
        data.setdefault("institutional_access", "unknown")
        if expired or institutional:
            data["institutional_checked_at"] = timestamp
        data["checked_at"] = timestamp
        data["state_mtime_ns"] = self.state_path.stat().st_mtime_ns if self.state_path.is_file() else None
        write_private_json(self.path, data)


class AuthenticationRecovered(AgentError):
    """A fresh institutional page was verified; retry the interrupted paper."""
