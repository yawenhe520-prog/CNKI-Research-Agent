"""User-confirmed import of a special paper's manually downloaded file."""
import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from app.download_store import DATA_ROOT, Library, Manifest, download_lock, now
from app.paper_files import InvalidPaper, same_paper, validate_paper_file
from app.selection import read_selection
from app.utils import AgentError, UserStopped, write_private_json


def recent_files(directories, since_ns):
    candidates = []
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.suffix.lower() in {".pdf", ".caj", ".nh", ".kdh"} and path.is_file():
                if path.stat().st_mtime_ns >= since_ns:
                    candidates.append(path)
    return sorted(set(candidates), key=lambda path: path.stat().st_mtime_ns, reverse=True)


def receive_manual_file(paper, destination, since_ns, read_input, *, poll=None, downloads_dir=None):
    directories = [downloads_dir or Path.home() / "Downloads", destination.parent]
    print(f"Manual import for: {paper.title}")
    pending_events = []
    while True:
        answer = read_input("Download manually, then Enter to detect files; or enter the full file path; q to stop: ").strip()
        if answer.lower() == "q":
            raise UserStopped("Manual download remains pending. Resume with download --resume-manual.")
        pending_events.extend(poll() if poll else [])
        if answer:
            candidates = [Path(answer.strip('\"\'')).expanduser()]
        else:
            try:
                candidates = pending_events or recent_files(directories, since_ns)
            except OSError:
                print("Could not scan Downloads. Enter the downloaded file's full path.")
                continue
        if not candidates:
            print("No new completed PDF/CAJ detected. Finish the download or enter its full path.")
            continue
        for index, item in enumerate(candidates, 1):
            print(f"{index}. {item if isinstance(item, Path) else item.suggested_filename}")
        if len(candidates) > 1:
            choice = read_input("File number for this paper (Enter to rescan): ").strip()
            if not choice.isdigit() or not 1 <= int(choice) <= len(candidates):
                continue
            source = candidates[int(choice) - 1]
        else:
            source = candidates[0]
        try:
            if isinstance(source, Path):
                metadata = validate_paper_file(source)
            else:
                source.save_as(str(destination))
                metadata = validate_paper_file(destination)
            if read_input(f"Confirm this file belongs to '{paper.title}' [y/N]: ").strip().lower() not in {"y", "yes"}:
                if source in pending_events:
                    pending_events.remove(source)
                continue
            if isinstance(source, Path) and source.resolve() != destination.resolve():
                shutil.copyfile(source, destination)
            if validate_paper_file(destination) != metadata:
                raise InvalidPaper("file_changed_during_import")
            return
        except (InvalidPaper, OSError) as exc:
            if source in pending_events:
                pending_events.remove(source)
            # File paths may contain private information; report validation codes only.
            print(f"Manual import not accepted: {str(exc) if isinstance(exc, InvalidPaper) else type(exc).__name__}. Try a completed PDF/CAJ.")


def validate_manual_identity(paper, staging, library):
    metadata = validate_paper_file(staging)
    if any(row.get("sha256") == metadata["sha256"] and not same_paper(paper.model_dump(), row)
           for row in library.rows):
        raise InvalidPaper("file_already_belongs_to_another_paper")


def resume_manual_downloads(task, *, read_input=input, data_root=DATA_ROOT):
    from app.download import confirm_download, promote_file, refresh_exports, reuse_file

    task, data_root = Path(task).resolve(), Path(data_root).resolve()
    with download_lock(data_root):
        manifest, library = Manifest(task), Library(data_root)
        selected = read_selection(task)
        papers = [paper for paper in selected
                  if manifest.records.get(paper.paper_id, {}).get("download_status") == "manual_download_required"]
        if not papers:
            raise AgentError("No selected papers require manual download in this task.")
        if not confirm_download(papers, task, False, read_input):
            return {"status": "cancelled", "selected": len(papers)}
        finished = False
        try:
            for paper in papers:
                if reuse_file(paper, task, manifest, library):
                    continue
                directory = data_root / "papers" / ".staging"
                directory.mkdir(parents=True, exist_ok=True)
                descriptor, name = tempfile.mkstemp(prefix="manual-", suffix=".part", dir=directory)
                os.close(descriptor)
                staging = Path(name)
                try:
                    receive_manual_file(paper, staging, manifest.records[paper.paper_id].get("manual_download_since_ns", 0), read_input)
                    validate_manual_identity(paper, staging, library)
                    if paper.paper_id not in {p.paper_id for p in read_selection(task)}:
                        raise UserStopped("Paper was deselected. Manual file was not imported.")
                    record = promote_file(paper, task, staging, manifest, library)
                    print(f"downloaded (manual import): {record['filename']}")
                finally:
                    # Publication records its own staging path for crash recovery.
                    if staging.exists() and manifest.records[paper.paper_id].get("staging_path") != str(staging):
                        staging.unlink()
            finished = True
        finally:
            refresh_exports(task, manifest, library)
            counts = Counter(row["download_status"] for row in manifest.records.values() if row.get("selected"))
            complete = finished and all(row.get("download_status") in {"downloaded", "already_exists"}
                                        for row in manifest.records.values() if row.get("selected"))
            summary = {"status": "completed" if complete else "incomplete", "selected": len(selected),
                       "dry_run": False, "counts": dict(counts), "updated_at": now()}
            write_private_json(task / "download_status.json", summary)
            print(f"Manual import results: {dict(counts)}")
        return summary
