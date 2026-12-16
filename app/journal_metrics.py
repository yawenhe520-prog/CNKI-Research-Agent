"""Observed CNKI journal indicators and an atomic, year-aware CSV cache."""
import csv
import os
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.utils import ROOT

METRICS_PATH = ROOT / "data" / "journal_metrics.csv"


def normalize_journal_name(name):
    text = unicodedata.normalize("NFKC", name or "").casefold()
    text = text.translate(str.maketrans({"·": ".", "•": ".", "—": "-", "–": "-", "【": "(", "】": ")"}))
    return re.sub(r"\s+", "", text)


class JournalMetric(BaseModel):
    journal_name: str
    journal_name_normalized: str = ""
    issn: str | None = None
    cn_number: str | None = None
    composite_impact_factor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    comprehensive_impact_factor: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    impact_factor_year: int | None = Field(default=None, ge=1900, le=2100)
    impact_factor_type: Literal["publication_year", "latest_available"] | None = None
    is_cssci: bool | None = None
    is_cssci_extended: bool | None = None
    is_pkucore: bool | None = None
    is_cscd: bool | None = None
    journal_level: str | None = None
    source_url: str | None = None
    last_updated: str = Field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
    journal_metric_match_status: str = "unavailable"
    classification_evidence: str | None = None
    metric_note: str | None = None

    @model_validator(mode="after")
    def normalize(self):
        self.journal_name_normalized = normalize_journal_name(self.journal_name)
        self.issn = self.issn.upper() if self.issn else None
        self.cn_number = self.cn_number.upper() if self.cn_number else None
        return self


def identity_conflict(paper, metric):
    return any(getattr(paper, key, None) and getattr(metric, key) and
               getattr(paper, key).upper() != getattr(metric, key).upper()
               for key in ("issn", "cn_number"))


def match_journal(paper, metrics):
    """Fuzzy matches are suggestions only; they never supply indicator values."""
    for field, value, status in (
        ("issn", paper.issn, "matched_issn"),
        ("cn_number", paper.cn_number, "matched_cn"),
        ("journal_name_normalized", normalize_journal_name(paper.journal), "matched_name"),
    ):
        candidates = [m for m in metrics if value and (getattr(m, field) or "").casefold() == value.casefold()]
        if not candidates:
            continue
        if any(identity_conflict(paper, item) for item in candidates):
            return None, "uncertain"
        if paper.journal and any(normalize_journal_name(paper.journal) != item.journal_name_normalized for item in candidates):
            # Different editions can share ISSN/CN. A renamed title needs evidence.
            return None, "uncertain"
        identities = {(m.journal_name_normalized, m.issn, m.cn_number) for m in candidates}
        if len(identities) > 1:
            return None, "uncertain"
        # Prefer the paper's publication year, then the latest observed edition.
        candidates.sort(key=lambda m: (m.impact_factor_year == paper.year if paper.year else False,
                                       m.impact_factor_year or 0, m.last_updated), reverse=True)
        metric = candidates[0]
        if metric.journal_metric_match_status == "uncertain":
            return None, "uncertain"
        return metric, status if metric.source_url else "unavailable"
    name = normalize_journal_name(paper.journal)
    if len(name) >= 4 and any(SequenceMatcher(None, name, m.journal_name_normalized).ratio() >= .92 for m in metrics):
        return None, "uncertain"
    return None, "unavailable"


class JournalCache:
    def __init__(self, path=METRICS_PATH):
        self.path = Path(path)
        self.metrics = []
        if self.path.is_file():
            with self.path.open(encoding="utf-8-sig", newline="") as stream:
                self.metrics = [JournalMetric.model_validate({k: None if v in ("", "NA") else v for k, v in row.items()}) for row in csv.DictReader(stream)]
        else:
            self.save()

    def find(self, paper):
        return match_journal(paper, self.metrics)

    def put(self, metric):
        key = lambda m: (m.journal_name_normalized, m.issn, m.cn_number, m.impact_factor_year)
        self.metrics = [m for m in self.metrics if key(m) != key(metric)] + [metric]
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(JournalMetric.model_fields))
            writer.writeheader()
            for metric in self.metrics:
                writer.writerow({k: "NA" if v is None else v for k, v in metric.model_dump().items()})
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)


def parse_journal_observation(observed, source_url):
    """Parse only labeled values and badges from the journal's own header."""
    from app.parser import parse_identifier

    metric = JournalMetric(journal_name=observed["journal_name"], source_url=source_url, journal_metric_match_status="matched_name")
    entries = observed.get("entries", [])
    for field, label in (("issn", "ISSN"), ("cn_number", "CN")):
        values = {value for item in entries if item["label"].strip().upper() == label
                  if (value := parse_identifier(field, item["value"]))}
        if len(values) == 1:
            setattr(metric, field, values.pop())
        elif len(values) > 1:
            metric.journal_metric_match_status = "uncertain"
            metric.metric_note = "期刊标识冲突"
    factors = {}
    for label, field in (("复合影响因子", "composite_impact_factor"), ("综合影响因子", "comprehensive_impact_factor")):
        found = set()
        for item in entries:
            match = re.fullmatch(r"[（(](\d{4})版[)）]\s*" + label, item["label"].strip())
            if match and re.fullmatch(r"\d+(?:\.\d+)?", item["value"].strip()):
                found.add((int(match[1]), float(item["value"])))
        if len(found) == 1:
            factors[field] = found.pop()
        elif len(found) > 1:
            metric.metric_note = "影响因子来源存在歧义"
            metric.journal_metric_match_status = "uncertain"
    years = {value[0] for value in factors.values()}
    if len(years) == 1:
        metric.impact_factor_year = years.pop()
        metric.impact_factor_type = "latest_available"
        for field, (_, value) in factors.items():
            setattr(metric, field, value)
    elif len(years) > 1:
        metric.metric_note = "复合与综合影响因子年份不一致"
        metric.journal_metric_match_status = "uncertain"
    badges = observed.get("badges", [])
    evidence = []
    levels = []
    for badge in badges:
        text = badge["text"].strip()
        if re.fullmatch(r"CSSCI\s*(?:扩展(?:版)?|扩展来源(?:版)?)", text, re.I):
            metric.is_cssci_extended = True
            levels.append("CSSCI扩展版")
        elif text.upper() == "CSSCI":
            metric.is_cssci = True
            levels.append("CSSCI")
        elif text == "北大核心":
            metric.is_pkucore = True
            levels.append("北大核心")
        elif re.fullmatch(r"CSCD(?:\s*[（(].+[)）])?", text, re.I):
            metric.is_cscd = True
            levels.append(text)
        else:
            continue
        evidence.append(text + (": " + badge["title"].strip() if badge.get("title") else ""))
    metric.journal_level = "; ".join(dict.fromkeys(levels)) or None
    metric.classification_evidence = "; ".join(evidence) or None
    return metric


# These selectors were inspected on CNKI's rendered journal catalog/detail pages.
JOURNAL_TITLE = "h3.titbox"
JOURNAL_ENTRIES = "#JournalBaseInfo p.hostUnit, #evaluateInfo p.hostUnit"
JOURNAL_BADGES = ".journalType2 > span"
JOURNAL_CATALOG_LINKS = "a[title]:has(.detials)"


def read_journal_page(page):
    heading = page.locator(JOURNAL_TITLE)
    name = heading.evaluate("e => Array.from(e.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim()")
    entries = []
    for row in page.locator(JOURNAL_ENTRIES).all():
        if row.is_visible() and row.locator("label").count() == 1 and row.locator("span").count() == 1:
            entries.append({"label": row.locator("label").inner_text().strip(), "value": row.locator("span").inner_text().strip()})
    badges = [{"text": node.inner_text().strip(), "title": node.get_attribute("title") or ""}
              for node in page.locator(JOURNAL_BADGES).all() if node.is_visible()]
    return {"journal_name": name, "entries": entries, "badges": badges}


def apply_metric(paper, metric, status):
    paper.journal_metric_match_status = status
    if status == "uncertain":
        for field in ("composite_impact_factor", "comprehensive_impact_factor", "impact_factor_year", "impact_factor_type", "impact_factor_source", "is_cssci", "is_cssci_extended", "is_pkucore", "is_cscd", "journal_level", "classification_evidence"):
            setattr(paper, field, None)
        return
    if metric is None:
        return
    for field in ("composite_impact_factor", "comprehensive_impact_factor", "impact_factor_year",
                  "is_cssci", "is_cssci_extended", "is_pkucore", "is_cscd", "journal_level", "classification_evidence"):
        setattr(paper, field, getattr(metric, field))
    paper.impact_factor_type = ("publication_year" if paper.year == metric.impact_factor_year else "latest_available") if metric.impact_factor_year else None
    paper.impact_factor_source = metric.source_url
    for field in ("issn", "cn_number"):
        if getattr(paper, field) is None:
            setattr(paper, field, getattr(metric, field))


def enrich_journal(context, guard, paper, cache, settings, logger):
    from urllib.parse import urlencode, urlsplit
    from playwright.sync_api import Error as PlaywrightError
    from app.browser import navigate
    from app.utils import NavigationError, browser_error_message
    import time

    metric, status = cache.find(paper)
    if metric is not None or status == "uncertain" or not paper.journal:
        apply_metric(paper, metric, status)
        return
    page = context.new_page()
    source_url = None
    try:
        guard.delay(page, settings.request_delay_seconds)
        url = paper.journal_source_url
        if not url:
            # This public catalog search route/field was observed through its UI.
            url = "https://navi.cnki.net/knavi/journals/search?" + urlencode({"q": paper.journal, "field": "TI", "language": "CHS"})
            navigate(page, url, guard, logger)
            deadline = time.monotonic() + settings.timeout_ms / 1000
            links = []
            while time.monotonic() < deadline:
                guard.check(page)
                links = [link for link in page.locator(JOURNAL_CATALOG_LINKS).all() if link.is_visible()]
                if links or page.get_by_text(re.compile(r"找到\s*0\s*条结果")).first.is_visible():
                    break
                page.wait_for_timeout(200)
            exact = [link for link in links if normalize_journal_name(link.get_attribute("title")) == normalize_journal_name(paper.journal)]
            if len(exact) != 1:
                paper.journal_metric_match_status = "uncertain" if links else "unavailable"
                cache.put(JournalMetric(journal_name=paper.journal, journal_metric_match_status=paper.journal_metric_match_status,
                                        metric_note="目录无唯一精确匹配"))
                return
            url = exact[0].get_attribute("href")
            guard.delay(page, settings.request_delay_seconds)
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname != "navi.cnki.net":
            paper.journal_metric_match_status = "uncertain"
            return
        navigate(page, url, guard, logger)
        source_url = page.url
        deadline = time.monotonic() + settings.timeout_ms / 1000
        while not page.locator(JOURNAL_TITLE).is_visible() and time.monotonic() < deadline:
            guard.check(page)
            page.wait_for_timeout(200)
        guard.check(page)
        if not page.locator(JOURNAL_TITLE).is_visible():
            paper.journal_metric_match_status = "unavailable"
            return
        more = page.get_by_role("link", name="更多介绍", exact=True)
        if more.is_visible():
            more.click()
            guard.delay(page, settings.request_delay_seconds)
        observed = read_journal_page(page)
        metric = parse_journal_observation(observed, source_url)
        matched, status = match_journal(paper, [metric])
        if matched is None:
            if normalize_journal_name(paper.journal) == metric.journal_name_normalized:
                cache.put(metric)
            paper.journal_metric_match_status = "uncertain"
            return
        cache.put(metric)
        apply_metric(paper, matched, status)
    except (PlaywrightError, NavigationError) as exc:
        guard.check(page)
        logger.warning("Journal metrics unavailable for %s: %s", paper.journal, browser_error_message(exc))
        paper.journal_metric_match_status = "unavailable"
    finally:
        page.close()
