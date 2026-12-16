"""A dedicated, independently running macOS Chrome, reachable only on loopback."""
import http.client
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from app.session import profile_lock, profile_ownership, profile_path
from app.utils import AgentError, STATE_PATH, write_private_json

CDP_ENDPOINT = "http://127.0.0.1:9222"
CHROME_EXECUTABLE = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
NOT_RUNNING = "CNKI external browser is not running.\n\nRun:\npython agent.py browser-start"


def listener_processes():
    """Read only listeners on the fixed CDP port; never inspect browser command lines."""
    try:
        result = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP:9222", "-sTCP:LISTEN", "-Fpn"],
                                capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        raise AgentError("Cannot verify the local CDP listener; browser attachment refused.") from None
    if result.returncode not in {0, 1}:
        raise AgentError("Cannot verify the local CDP listener; browser attachment refused.")
    pid, listeners = None, []
    for line in result.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            listeners.append((pid, line[1:]))
    return listeners


def endpoint_available():
    connection = http.client.HTTPConnection("127.0.0.1", 9222, timeout=1)
    try:
        connection.request("GET", "/json/version")
        response = connection.getresponse()
        if response.status != 200:
            return False
        payload = response.read(65537)
        if len(payload) > 65536:
            return False
        info = json.loads(payload)
        endpoint = urlsplit(info.get("webSocketDebuggerUrl", ""))
        return (endpoint.scheme == "ws" and endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
                and endpoint.port == 9222 and endpoint.path.startswith("/devtools/browser/")
                and not endpoint.username and not endpoint.password)
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def probe_external_browser(state_path=STATE_PATH):
    if sys.platform != "darwin":
        raise AgentError("External CNKI Chrome mode currently requires macOS. Use --browser-mode playwright on this platform.")
    listeners = listener_processes()
    if not listeners:
        return False
    if any(address not in {"127.0.0.1:9222", "[::1]:9222"} for _, address in listeners):
        raise AgentError("CDP port 9222 is not restricted to localhost. Close that browser and run python agent.py browser-start.")
    owner = profile_ownership(state_path, "chrome", "external_cdp")
    if not owner["browser_pid_alive"] or {pid for pid, _ in listeners} != {owner["browser_pid"]}:
        raise AgentError("Port 9222 belongs to another process/profile. Close that listener before running python agent.py browser-start.")
    return endpoint_available()


def require_external_browser(state_path=STATE_PATH):
    if not probe_external_browser(state_path):
        raise AgentError(NOT_RUNNING)


def start_external_browser(logger, state_path=STATE_PATH):
    with profile_lock(state_path, logger, browser_engine="chrome", browser_mode="external_cdp"):
        if probe_external_browser(state_path):
            print(f"CNKI external browser is already running.\nCDP endpoint: {CDP_ENDPOINT}")
            return
        if profile_ownership(state_path, "chrome", "external_cdp")["browser_pid_alive"]:
            raise AgentError("The dedicated CNKI Chrome is running but CDP is unavailable. Close that Agent browser, then run python agent.py browser-start.")
        # Detect an occupied port even when its owner is not visible to lsof.
        with socket.socket() as reservation:
            try:
                reservation.bind(("127.0.0.1", 9222))
            except OSError:
                raise AgentError("Local port 9222 is occupied. No browser was started.") from None
        if not CHROME_EXECUTABLE.is_file():
            raise AgentError("Stable Google Chrome was not found in /Applications. Install it before running browser-start.")
        profile = profile_path(state_path, "chrome", "external_cdp").resolve()
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        command = [str(CHROME_EXECUTABLE), "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222",
                   f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "about:blank"]
        # Separate session and no inherited pipes: exiting the Agent does not
        # terminate Chrome. Do not copy raw Chrome stderr or page data into logs.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        write_private_json(state_path.parent / "cdp_browser_process.json", {
            "pid": process.pid, "executable": str(CHROME_EXECUTABLE), "profile": str(profile), "endpoint": CDP_ENDPOINT,
        })
        logger.info("External Chrome started independently; pid=%s; profile=%s; endpoint=%s", process.pid, profile, CDP_ENDPOINT)
        for _ in range(40):
            code = process.poll()
            if code is not None:
                logger.error("External Chrome exited during startup; pid=%s; returncode=%s", process.pid, code)
                raise AgentError(f"External Chrome exited during startup (exit code/signal {code}). No automatic restart was attempted.")
            if probe_external_browser(state_path):
                print(f"CNKI external browser is running.\nCDP endpoint: {CDP_ENDPOINT}\nPersistent profile: {profile}\nNext: python agent.py login")
                return
            time.sleep(0.25)
        raise AgentError("Chrome was started but CDP did not become available. Inspect its window; no second browser was launched.")
