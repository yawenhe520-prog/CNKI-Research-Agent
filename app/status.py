"""Local status only; saved browser state alone does not prove access."""
import json
from datetime import datetime, timezone

from app.download_store import DATA_ROOT, Library, Manifest, valid_stored_file
from app.session import backup_path, profile_path, session_status_path
from app.utils import AgentError, OUTPUT_ROOT, STATE_PATH


def status_report(output_root=OUTPUT_ROOT, data_root=DATA_ROOT, state_path=STATE_PATH, browser_engine="chromium", browser_mode="playwright"):
    external = {}
    if browser_mode == "external_cdp":
        from app.external_browser import CDP_ENDPOINT, probe_external_browser
        browser_engine = "chrome"
        try:
            available = probe_external_browser(state_path)
            endpoint = "available" if available else "unavailable"
        except AgentError as exc:
            available, endpoint = False, f"refused: {exc}"
        external = {"CDP endpoint": endpoint, "CDP address": CDP_ENDPOINT,
                    "Browser running": "yes" if available else "no" if endpoint == "unavailable" else "unknown"}
    session = "unknown"
    checked_at = None
    evidence = session_status_path(state_path, browser_engine, browser_mode)
    profile = profile_path(state_path, browser_engine, browser_mode)
    state_path = backup_path(state_path, browser_engine, browser_mode)
    saved = {}
    if evidence.is_file():
        saved = json.loads(evidence.read_text())
        if saved.get("browser_engine") != browser_engine or saved.get("browser_mode", "playwright") != browser_mode:
            saved = {}
        current_mtime = state_path.stat().st_mtime_ns if state_path.is_file() else None
        if saved and saved.get("state_mtime_ns") == current_mtime:
            checked_at = saved.get("institutional_checked_at", saved.get("checked_at"))
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(checked_at)).total_seconds()
            observed = saved.get("institutional_access", saved.get("status", "unknown"))
            if observed == "expired" or 0 <= age < 3600:
                session = observed
    tasks = sorted((p for p in output_root.iterdir() if p.is_dir() and (p / "query.yaml").is_file()), key=lambda p: p.name) if output_root.is_dir() else []
    rows = Library(data_root).rows
    downloaded = [row for row in rows if valid_stored_file(row)]
    failed = 0
    latest_download = None
    for task in tasks:
        for row in Manifest(task).records.values():
            failed += row.get("download_status") == "failed"
            if valid_stored_file(row) and row.get("download_time"):
                latest_download = max(latest_download or "", row["download_time"])
    if browser_mode == "external_cdp" and not available and session == "valid":
        session = "unknown"
    return {"Browser mode": browser_mode, **external, "Browser engine": browser_engine,
            "Persistent profile": str(profile) if browser_mode == "external_cdp" else "found" if profile.is_dir() else "not found",
            "Profile directory": str(profile), "CNKI session": session, "Session last checked": checked_at or "NA",
            "Persistent CNKI profile": "found" if profile.is_dir() else "not found",
            "Last successful authentication": saved.get("last_successful_authentication", "NA"),
            "Last successful access": saved.get("last_successful_access", "NA"),
            "Institutional access": session, "CNKI institutional access": session, "browser_state backup": "found" if state_path.is_file() else "not found",
            "Total searches": len(tasks), "Library papers": len(downloaded), "Downloaded": len(downloaded),
            "Failed downloads": failed, "Latest search": tasks[-1].name if tasks else "NA",
            "Latest download": latest_download or "NA"}


def print_status(browser_engine="chromium", browser_mode="playwright"):
    for name, value in status_report(browser_engine=browser_engine, browser_mode=browser_mode).items():
        print(f"{name}: {value}")
