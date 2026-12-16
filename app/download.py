"""Manual selection, resumable downloads, and local library publication."""
import logging
import os
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError

from app.bibliography import export_bibtex
from app.browser import browser_session
from app.download_browser import DownloadAccess, DownloadBrowser
from app.download_routes import ManualDownloadRequired
from app.download_diagnostics import download_error_message, log_download_failure, target_closed_error
from app.download_store import DATA_ROOT, Library, Manifest, download_lock, link_paper, now, valid_stored_file
from app.models import Paper
from app.paper_files import InvalidPaper, available_filename, build_paper_filename, same_paper, validate_paper_file
from app.selection import DOWNLOAD_FIELDS, ensure_selection, qualified_papers, read_selection
from app.session import AuthenticationRecovered
from app.utils import AgentError, NavigationError, STATE_PATH, UserStopped, safe_url, write_private_json


def download_logger(task):
    logger = logging.getLogger("cnki_download")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    path = task / "download.log"
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def confirm_download(papers, task, dry_run, read_input):
    print(f"Search task: {task}\nSelected papers: {len(papers)}\nDry run: {dry_run}")
    for index, paper in enumerate(papers, 1):
        print(f"{index}. {paper.title}")
    if not papers:
        return False
    prompt = "Proceed with entry inspection (no downloads)? [Y/n]: " if dry_run else "Proceed with download? [Y/n]: "
    while True:
        answer = read_input(prompt).strip().lower()
        if answer in {"", "y", "yes", "n", "no"}:
            return answer not in {"n", "no"}
        print("Please answer y or n.")


def session_observation(data_root, status):
    write_private_json(data_root / "download_session.json", {
        "status": status, "checked_at": now(),
        "state_mtime_ns": STATE_PATH.stat().st_mtime_ns if STATE_PATH.is_file() else None,
    })


def reuse_file(paper, task, manifest, library):
    record = manifest.records.get(paper.paper_id, {})
    found = library.find(paper)
    if found is None and same_paper(paper.model_dump(), record.get("paper", {})) and valid_stored_file(record):
        found = record
    if found is None:
        return None
    record = manifest.update(paper, selected=True, download_status="already_exists", download_error=None,
                             **{key: found.get(key) for key in DOWNLOAD_FIELDS + ["sha256"] if key not in {"download_status", "download_error"}})
    library.register(paper, record, task)
    link_paper(task, record)
    return record


def promote_file(paper, task, staging, manifest, library):
    metadata = validate_paper_file(staging)
    directory = library.root / "papers"
    directory.mkdir(parents=True, exist_ok=True)
    filename = available_filename(directory, paper, metadata["file_type"])
    destination = directory / filename
    record = manifest.update(paper, selected=True, download_status="downloading", download_error=None,
                             download_time=now(), filename=filename, local_file_path=str(destination.resolve()),
                             staging_path=str(staging), **metadata)
    # Both durable indexes know the destination before publication. A crash
    # after os.link can therefore be recovered from another search task too.
    library.register(paper, record, task)
    os.link(staging, destination)  # Exclusive: never overwrites another paper.
    staging.unlink()
    record = manifest.update(paper, download_status="downloaded", staging_path=None)
    library.register(paper, record, task)
    link_paper(task, record)
    return record


def refresh_exports(task, manifest, library):
    ensure_selection(task, manifest=manifest.records)
    selected = read_selection(task)
    selected_ids = {paper.paper_id for paper in selected}
    for identity, record in list(manifest.records.items()):
        if record.get("selected") != (identity in selected_ids):
            manifest.update(Paper.model_validate(record["paper"]), selected=identity in selected_ids)
    export_bibtex(task, selected, manifest.records)
    library.export()


def export_task(task, data_root=DATA_ROOT):
    with download_lock(data_root):
        manifest, library = Manifest(task), Library(data_root)
        refresh_exports(task, manifest, library)
    print(f"Selection: {task / 'download_selection.xlsx'}\nBibTeX: {task / 'references.bib'}\nLibrary: {data_root / 'library.xlsx'}")


def run_download(task, settings, *, dry_run=False, read_input=input, data_root=DATA_ROOT, resume_manual=False):
    if resume_manual:
        if dry_run:
            raise AgentError("--resume-manual cannot be combined with --dry-run.")
        from app.manual_download import resume_manual_downloads
        return resume_manual_downloads(task, read_input=read_input, data_root=data_root)
    task, data_root = Path(task).resolve(), Path(data_root).resolve()
    with download_lock(data_root):
        papers = read_selection(task)
        if not confirm_download(papers, task, dry_run, read_input):
            print("No downloads started.")
            return {"status": "cancelled", "selected": len(papers)}
        logger = download_logger(task)
        logger.info("Download command started; agent_pid=%s; selected=%s", os.getpid(), len(papers))
        manifest, library = Manifest(task), Library(data_root)
        report, finished = [], False
        if not dry_run:
            ids = {p.paper_id for p in papers}
            for paper in qualified_papers(task).values():
                values = {"selected": paper.paper_id in ids}
                previous = manifest.records.get(paper.paper_id, {})
                if paper.paper_id in ids and not (previous.get("download_status") in {"downloaded", "already_exists"}
                                                  and valid_stored_file(previous)):
                    values.update(download_status="pending", download_error=None)
                if paper.paper_id not in ids and manifest.records.get(paper.paper_id, {}).get("download_status") not in {"downloaded", "already_exists"}:
                    values["download_status"] = "skipped"
                manifest.update(paper, **values)
        try:
            with ExitStack() as stack:
                context = access = browser = None
                current = None

                def paused(reason):
                    if not dry_run:
                        if manifest.records.get(current.paper_id, {}).get("download_error") != "authentication_or_error_page":
                            manifest.update(current, download_status="manual_action_required", download_error=reason)
                    if "authentication" in reason.lower() or "login" in reason.lower():
                        session_observation(data_root, "expired")

                # Plan local reuse first so an entirely cached run needs no Chrome.
                # This is the only browser acquisition, outside all paper/retry loops.
                try:
                    needs_browser = dry_run
                    if not dry_run:
                        for paper in papers:
                            record = manifest.records.get(paper.paper_id, {})
                            same_identity = same_paper(paper.model_dump(), record.get("paper", {}))
                            if library.find(paper) or same_identity and valid_stored_file(record):
                                continue
                            staged = record.get("staging_path")
                            if staged and same_identity and valid_stored_file(record | {"local_file_path": staged}):
                                continue
                            needs_browser = True
                            break
                    if needs_browser:
                        context, guard = stack.enter_context(browser_session(settings, logger, accept_downloads=not dry_run))
                        access = DownloadAccess(context, guard, logger, paused, read_input)
                        browser = DownloadBrowser(context, access, settings, logger)
                except (AgentError, OSError, PlaywrightError) as exc:
                    log_download_failure(logger, exc, stage="command browser preflight/startup", context=context)
                    raise

                for index, paper in enumerate(papers, 1):
                    current = paper
                    if browser is not None:
                        browser.paper_index = index
                        lifecycle = context.__dict__.get("_cnki_lifecycle")
                        if lifecycle:
                            lifecycle.paper_index = index
                            lifecycle.paper_id = paper.paper_id
                            lifecycle.paper_title = paper.title
                    # Changes to FALSE made during a run take effect before the next click.
                    if paper.paper_id not in {p.paper_id for p in read_selection(task)}:
                        if not dry_run:
                            manifest.update(paper, selected=False, download_status="skipped")
                        continue
                    print(f"\nPaper {index}/{len(papers)}: {paper.title}")
                    logger.info("Paper=%s; journal=%s; detail=%s; dry_run=%s", paper.title, paper.journal, safe_url(paper.detail_url or ""), dry_run)
                    staging = None
                    try:
                        if not dry_run:
                            reused = reuse_file(paper, task, manifest, library)
                            if reused:
                                print(f"already_exists: {reused['filename']}")
                                logger.info("already_exists; filename=%s; path=%s; bytes=%s", reused["filename"], reused["local_file_path"], reused["file_size"])
                                continue
                            previous = manifest.records.get(paper.paper_id, {})
                            saved_stage = previous.get("staging_path")
                            if saved_stage and same_paper(paper.model_dump(), previous.get("paper", {})) and valid_stored_file(previous | {"local_file_path": saved_stage}):
                                promote_file(paper, task, Path(saved_stage), manifest, library)
                                continue
                            if browser is not None and not browser.connected():
                                logger.error("Persistent browser disconnected; remaining papers are not attempted.")
                                print("Persistent browser disconnected. Stopping this run; remaining papers are not attempted.")
                                break
                            manifest.update(paper, download_status="downloading", selected=True, download_error=None,
                                            attempt_count=previous.get("attempt_count", 0) + 1, last_attempt=now())
                        if browser is None:
                            raise AgentError("A local resumable file changed after preflight. Progress saved; rerun the command.")
                        ready_to_publish = False
                        authentication_retry = target_retry = 0
                        while True:
                            try:
                                page, kind = browser.open(paper)
                                filename = build_paper_filename(paper.year, paper.first_author, paper.title, paper.journal, kind)
                                print(f"Download type: {kind.upper()}\nPlanned filename: {filename}")
                                logger.info("Entry=%s; planned filename=%s", kind.upper(), filename)
                                if dry_run:
                                    report.append({"paper_id": paper.paper_id, "title": paper.title, "entry_type": kind,
                                                   "planned_filename": filename, "status": "entry_found"})
                                    break
                                if paper.paper_id not in {p.paper_id for p in read_selection(task)}:
                                    manifest.update(paper, selected=False, download_status="skipped")
                                    break
                                directory = data_root / "papers" / ".staging"
                                directory.mkdir(parents=True, exist_ok=True)
                                descriptor, name = tempfile.mkstemp(prefix="paper-", suffix=".part", dir=directory)
                                os.close(descriptor)
                                staging = Path(name)
                                manifest.update(paper, staging_path=str(staging), entry_type=kind)
                                try:
                                    browser.save(page, kind, staging)
                                except ManualDownloadRequired as exc:
                                    from app.manual_download import validate_manual_identity
                                    since_ns = manifest.records[paper.paper_id].get("manual_download_since_ns", time.time_ns())
                                    manifest.update(paper, download_status="manual_download_required", download_error=str(exc),
                                                    manual_download_since_ns=since_ns)
                                    refresh_exports(task, manifest, library)
                                    logger.warning("manual_download_required; paper=%s; %s", paper.title, exc)
                                    while True:
                                        browser.manual_save(paper, staging, since_ns, read_input)
                                        try:
                                            validate_manual_identity(paper, staging, library)
                                        except InvalidPaper as invalid:
                                            print(f"Manual import not accepted: {invalid}")
                                            continue
                                        break
                                    if paper.paper_id not in {p.paper_id for p in read_selection(task)}:
                                        raise UserStopped("Paper was deselected. Manual file was not imported.")
                                ready_to_publish = True
                                break
                            except AuthenticationRecovered:
                                if staging and staging.is_file():
                                    try:
                                        validate_paper_file(staging)
                                    except InvalidPaper:
                                        staging.unlink()
                                        staging = None
                                    else:
                                        ready_to_publish = True
                                        break
                                if authentication_retry:
                                    raise UserStopped("Authentication recurred after the one permitted retry. Progress saved; use python agent.py login --force if needed.") from None
                                authentication_retry += 1
                                browser.close_paper()
                                logger.info("Retrying current paper once after verified authentication: %s", paper.title)
                                print("Session restored. Reopening the current paper (one retry).")
                                if not dry_run:
                                    manifest.update(paper, download_status="downloading", download_error=None,
                                                    attempt_count=manifest.records[paper.paper_id]["attempt_count"] + 1, last_attempt=now())
                            except (PlaywrightError, NavigationError) as exc:
                                if not target_closed_error(exc) or target_retry or not browser.connected():
                                    raise
                                browser.log_failure(exc)
                                if staging and staging.is_file():
                                    try:
                                        validate_paper_file(staging)
                                    except InvalidPaper:
                                        staging.unlink()
                                        staging = None
                                    else:
                                        ready_to_publish = True
                                        break
                                target_retry += 1
                                browser.close_paper()
                                logger.warning("Download target closed; reopening current paper once: %s", paper.title)
                                print("Download target closed. Reopening the current paper in a new page (one retry).")
                                if not dry_run:
                                    manifest.update(paper, download_status="downloading", download_error=None,
                                                    attempt_count=manifest.records[paper.paper_id]["attempt_count"] + 1,
                                                    last_attempt=now(), staging_path=None)
                        if not ready_to_publish:
                            continue
                        browser.stage = "validate and publish file"
                        record = promote_file(paper, task, staging, manifest, library)
                        browser.stage = "save session backup after publication"
                        try:
                            guard.session.record(institutional=True)
                            session_observation(data_root, "valid")
                        except PlaywrightError as exc:
                            # The validated file is already durable; a closed browser
                            # during the ancillary state backup cannot undo the download.
                            browser.log_failure(exc)
                            logger.warning("File retained; browser state backup could not be refreshed.")
                        logger.info("downloaded; filename=%s; path=%s; bytes=%s; type=%s", record["filename"], record["local_file_path"], record["file_size"], record["file_type"])
                        print(f"downloaded: {record['filename']} ({record['file_size']} bytes)")
                    except (UserStopped, KeyboardInterrupt, EOFError):
                        if not dry_run and manifest.records.get(paper.paper_id, {}).get("download_status") == "downloading":
                            manifest.update(paper, download_status="pending", download_error="interrupted")
                        raise
                    except (AgentError, OSError, PlaywrightError) as exc:
                        error = str(exc) if isinstance(exc, InvalidPaper) else download_error_message(exc)
                        if browser is not None:
                            browser.log_failure(exc)
                        else:
                            log_download_failure(logger, exc, stage="start download browser", context=context)
                        if not dry_run:
                            manifest.update(paper, download_status="failed", download_error=error)
                        report.append({"paper_id": paper.paper_id, "title": paper.title, "status": "failed", "error": error})
                        logger.warning("failed; paper=%s; reason=%s", paper.title, error)
                        print(f"failed: {error}")
                        if browser is None:
                            raise
                        if browser is not None and not browser.connected():
                            print("Persistent browser disconnected. Stopping this run; remaining papers are not attempted.")
                            logger.error("Persistent browser disconnected; stop without cascading failures.")
                            break
                        if isinstance(exc, InvalidPaper) and error == "authentication_or_error_page" and context:
                            target = next((tab for tab in reversed(context.pages) if not tab.is_closed()), None)
                            if target:
                                access.pause(target, "Downloaded content was an authentication or error page; inspect manually.")
                                access.check_all()
                                manifest.update(paper, download_status="failed", download_error=error)
                    finally:
                        if staging and staging.exists():
                            record = manifest.records.get(paper.paper_id, {})
                            # Keep a validated staged file for checkpoint recovery only.
                            if not valid_stored_file(record | {"local_file_path": str(staging)}):
                                staging.unlink()
                        if browser is not None:
                            browser.close_paper()
                        if not dry_run:
                            refresh_exports(task, manifest, library)
                else:
                    finished = True
        finally:
            if dry_run:
                write_private_json(task / "download_dry_run.json", {"completed": finished, "checked_at": now(), "papers": report})
            else:
                refresh_exports(task, manifest, library)
            counts = Counter(row.get("download_status", "pending") for row in manifest.records.values() if row.get("selected"))
            summary = {"status": "completed" if finished and not report else "incomplete", "selected": len(papers), "dry_run": dry_run,
                       "counts": dict(counts), "updated_at": now()}
            if dry_run:
                summary["status"] = "completed" if finished and all(row["status"] == "entry_found" for row in report) else "incomplete"
                print(f"Dry-run entries found: {sum(row['status'] == 'entry_found' for row in report)} / {len(papers)}")
            else:
                write_private_json(task / "download_status.json", summary)
                print(f"\nSelected: {len(papers)}\nDownloaded: {counts['downloaded']}\nFailed: {counts['failed']}\nAlready exists: {counts['already_exists']}\nManual action required: {counts['manual_action_required']}\nManual download required: {counts['manual_download_required']}\nPending: {counts['pending']}")
        return summary
