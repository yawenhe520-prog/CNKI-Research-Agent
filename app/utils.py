import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

from app.models import SearchQuery, Settings

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "data" / "browser_state.json"
ENTRY_PATH = ROOT / "data" / "search_entry.json"
OUTPUT_ROOT = ROOT / "outputs" / "searches"


class AgentError(Exception):
    """An actionable error that is safe to show without browser internals."""


class UserStopped(AgentError):
    pass


class SelectorError(AgentError):
    pass


class NavigationError(AgentError):
    pass


def clean_text(value: str | None) -> str | None:
    text = " ".join((value or "").split())
    return text if text and text not in {"NA", "N/A", "--", "-"} else None


def parse_keywords(value: str) -> list[str]:
    return list(dict.fromkeys(word.strip() for word in re.split(r"[,，]", value) if word.strip()))


def safe_filename(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    # Keep the complete timestamp plus multibyte topic below macOS's filename limit.
    value = value.encode("utf-8")[:150].decode("utf-8", errors="ignore").rstrip(" .")
    if value.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        value = "_" + value
    return value or "search"


def safe_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"}:
        return "[non-HTTP page]"
    # Institutional gateways may embed authentication data in paths.
    path = parsed.path if (parsed.hostname or "").endswith(".cnki.net") else "/[path omitted]"
    return urlunsplit((parsed.scheme, parsed.hostname or "", path, "", ""))


def load_settings() -> Settings:
    with (ROOT / "config" / "default.yaml").open(encoding="utf-8") as stream:
        return Settings.model_validate(yaml.safe_load(stream))


def create_task(query: SearchQuery, output_root: Path = OUTPUT_ROOT) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    base = f"{query.created_at:%Y-%m-%d_%H%M%S}_{safe_filename(query.topic)}"
    number = 0
    while True:
        task = output_root / (base if not number else f"{base}_{number}")
        try:
            task.mkdir()
            break
        except FileExistsError:
            number += 1
    payload = query.model_dump(mode="json")
    from app.native_filters import filter_configuration
    payload.update(filter_configuration(query))
    payload.update(search_expression=query.expression, readable_expression=query.readable_expression,
                   effective_qualified_target=query.limit, candidate_limit=query.candidate_limit)
    (task / "query.yaml").write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return task


def setup_logging(task: Path | None = None) -> logging.Logger:
    logger = logging.getLogger("cnki_agent")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    paths = [ROOT / "logs" / "agent.log"]
    if task:
        paths.append(task / "search.log")
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    logger.info("Started at %s", datetime.now().astimezone().isoformat(timespec="seconds"))
    return logger


def write_private_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
    temporary.replace(path)


def browser_error_message(exc: Exception) -> str:
    # Playwright exceptions can contain complete URLs and request parameters.
    network_error = re.search(r"net::ERR_[A-Z_]+", str(exc))
    return f"{type(exc).__name__}" + (f" ({network_error.group()})" if network_error else "")
