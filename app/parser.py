import re
import hashlib
from urllib.parse import urljoin, urlsplit

from app import selectors as S
from app.models import Paper
from app.utils import SelectorError, clean_text, safe_url


def parse_year(text):
    match = re.search(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", text or "")
    return int(match.group()) if match else None


def parse_count(text):
    value = (clean_text(text) or "").replace(",", "").replace("，", "")
    # Rounded counts (e.g. 1.2万) are not exact observations.
    return int(value) if value.isdecimal() else None


def parse_record(headers, cells, query, detail_url):
    def field(name):
        for index, header in enumerate(headers):
            normalized = re.sub(r"\s+", "", header)
            if normalized in S.HEADER_FIELDS[name] and index < len(cells):
                return clean_text(cells[index])
        return None

    authors = field("authors")
    names = [name.strip() for name in re.split(r"[;；、\n]", authors or "") if name.strip()]
    return Paper(
        title=field("title"), authors=authors, first_author=names[0] if names else None,
        journal=field("journal"), year=parse_year(field("year")),
        citation_count=parse_count(field("citation_count")), detail_url=detail_url,
        download_count=parse_count(field("download_count")),
        search_topic=query.research_topic, search_keywords=clean_text("; ".join(query.user_keywords)) or "NA",
        user_keywords=clean_text("; ".join(query.user_keywords)), generated_keywords=clean_text("; ".join(query.generated_keywords)),
    )


def extract_row(row, headers, query, page_url, link=None):
    cells = row.locator(S.TABLE_CELLS).all_inner_texts()
    if link is None:
        link = next((candidate for candidate in row.locator(S.ARTICLE_LINK).all() if candidate.is_visible()), None)
    if link is None:
        raise SelectorError(f"Title link is not visible; selector={S.ARTICLE_LINK}; page={safe_url(page_url)}")
    href = link.get_attribute("href")
    detail_url = urljoin(page_url, href) if href else None
    if not detail_url or urlsplit(detail_url).scheme not in {"http", "https"}:
        raise SelectorError(f"Article link is missing or invalid; page={safe_url(page_url)}")
    paper = parse_record(headers, cells, query, detail_url)
    # The article link excludes row number, badges, and title-side action links.
    paper.title = clean_text(link.inner_text())
    for index, header in enumerate(headers):
        if re.sub(r"\s+", "", header) in S.HEADER_FIELDS["authors"]:
            names = [clean_text(text) for text in row.locator(S.TABLE_CELLS).nth(index).locator(S.LINKS).all_inner_texts()]
            names = [name for name in names if name and name not in {"等", "...", "更多"}]
            if names:
                paper.authors, paper.first_author = "; ".join(names), names[0]
    if not paper.title:
        raise SelectorError(f"Title is empty; selector={S.ARTICLE_LINK}; page={safe_url(page_url)}")
    return paper


def parse_identifier(field, text):
    value = clean_text(text)
    if not value:
        return None
    patterns = {
        "doi": r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]\s*)?(10\.\d{4,9}/[^\s<>]+)",
        "issn": r"(?:ISSN\s*[:：]?\s*)?(\d{4}-\d{3}[\dX])",
        "cn_number": r"(?:CN\s*[:：]?\s*)?(\d{2}-\d{4}/[A-Z0-9]+)",
    }
    match = re.fullmatch(patterns[field], value, re.I)
    return match.group(1) if match else None


def parse_source_line(text):
    # Only the observed bibliographic line; publication year is not inferred
    # from dates in abstracts or the platform's online-release timestamp.
    value = clean_text(text) or ""
    match = re.fullmatch(r"(?P<journal>.+?)\s*\.\s*(?P<year>\d{4})(?:\s*[,，]\s*(?P<volume>\d+))?\s*[（(]\s*(?P<issue>[^()（）]+)\s*[)）](?:\s*[:：]\s*(?P<pages>[0-9A-Za-z]+(?:\s*[-—–,+，]\s*[0-9A-Za-z]+)*))?(?:\s*查看该刊数据库收录来源)?", value)
    if not match:
        return {}
    fields = {name: clean_text(text) for name, text in match.groupdict().items()}
    fields["year"] = int(fields["year"])
    return fields


def apply_detail(paper, observed):
    metadata = {}
    for item in observed.get("metadata", []):
        if value := clean_text(item.get("content")):
            metadata.setdefault(item["name"].lower(), []).append(value)

    def meta(name):
        values = list(dict.fromkeys(metadata.get(name, [])))
        return values[0] if len(values) == 1 else None

    # Prefer directly rendered fields; conflicting/missing optional values stay NA.
    if abstract := clean_text(observed.get("abstract")) or meta("citation_abstract"):
        paper.abstract = abstract
    keywords = [text.strip(" ;；\n") for text in observed.get("keywords", []) if clean_text(text)]
    if keywords or meta("citation_keywords"):
        paper.keywords = clean_text("; ".join(dict.fromkeys(keywords))) or meta("citation_keywords")
    authors = [clean_text(text) for text in observed.get("authors", [])]
    authors = [name for name in authors if name] or metadata.get("citation_author", [])
    if authors:
        paper.authors, paper.first_author = "; ".join(authors), authors[0]
    if affiliations := observed.get("affiliations"):
        paper.author_affiliations = "; ".join(dict.fromkeys(text for value in affiliations if (text := clean_text(value)))) or None
    if not paper.title:
        paper.title = clean_text(observed.get("title")) or meta("citation_title")

    fields = parse_source_line(observed.get("source"))
    for field, name in (("journal", "citation_journal_title"), ("year", "citation_publication_date"), ("volume", "citation_volume"), ("issue", "citation_issue")):
        value = fields.get(field)
        if value is None:
            value = parse_year(meta(name)) if field == "year" else meta(name)
        if getattr(paper, field) is None and value is not None:
            setattr(paper, field, value)
    first, last = meta("citation_firstpage"), meta("citation_lastpage")
    paper.pages = paper.pages or fields.get("pages") or (f"{first}-{last}" if first and last and first != last else first)
    labels = {}
    for item in observed.get("labels", []):
        label = re.sub(r"[\s:：]", "", item["label"]).lower()
        labels.setdefault(label, []).append(item["value"])
    for field, names, meta_name in (
        ("doi", ("doi",), "citation_doi"),
        ("issn", ("issn", "issn号", "国际标准刊号"), "citation_issn"),
        ("cn_number", ("cn", "cn号", "国内统一刊号"), "citation_cn_number"),
    ):
        values = [value for name in names for value in labels.get(name, [])] + metadata.get(meta_name, [])
        if getattr(paper, field):
            values.append(getattr(paper, field))
        parsed = {identifier for value in values if (identifier := parse_identifier(field, value))}
        if len(parsed) == 1 and getattr(paper, field) is None:
            setattr(paper, field, parsed.pop())
        elif len(parsed) > 1:
            setattr(paper, field, None)
            paper.metadata_issues = ";".join(filter(None, [paper.metadata_issues, f"{field.upper()}冲突"]))


def ensure_paper_id(paper):
    if not paper.paper_id:
        identity = "|".join(str(value or "") for value in (paper.title, paper.authors, paper.journal, paper.year, urlsplit(paper.detail_url or "").path))
        paper.paper_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return paper.paper_id


def enrich_source_links(page, paper):
    # Inspected on the real article header, not related-article/sidebar links.
    affiliations = visible_texts(page.locator('.brief h3.author:not(#authorpart) a[href*="/organ/detail"]'))
    if affiliations:
        paper.author_affiliations = "; ".join(dict.fromkeys(affiliations))
    links = page.locator('.top-tip > span a[href*="navi.cnki.net/knavi/detail"]').all()
    for link in links:
        name = normalize_source_name(link.inner_text())
        if link.is_visible() and name == normalize_source_name(paper.journal):
            paper.journal_source_url = link.get_attribute("href")
            break


def normalize_source_name(value):
    from app.journal_metrics import normalize_journal_name
    return normalize_journal_name((value or "").strip().rstrip(". "))


def visible_texts(locator):
    return [node.inner_text() for node in locator.all() if node.is_visible()]


def enrich_detail(page, paper):
    def first_text(selector):
        return next(iter(visible_texts(page.locator(selector))), None)

    labels = []
    for row in page.locator(S.DETAIL_LABEL_ROWS).all():
        if row.is_visible():
            label = next(iter(visible_texts(row.locator(S.DETAIL_LABEL))), "")
            value = next(iter(visible_texts(row.locator(S.DETAIL_LABEL_VALUE))), "")
            labels.append({"label": label, "value": value})
    # CNKI appends affiliation numbers as <sup> children of author links.
    authors = [node.evaluate("e => Array.from(e.childNodes).filter(n => n.nodeName !== 'SUP').map(n => n.textContent).join('')") for node in page.locator(S.DETAIL_AUTHORS).all() if node.is_visible()]
    apply_detail(paper, {
        "title": first_text(S.DETAIL_TITLE),
        "authors": authors,
        "abstract": first_text(S.DETAIL_ABSTRACT),
        "keywords": visible_texts(page.locator(S.DETAIL_KEYWORDS)),
        "source": first_text(S.DETAIL_SOURCE),
        "labels": labels,
        "metadata": page.locator(S.DETAIL_METADATA).evaluate_all("els => els.map(e => ({name:e.name, content:e.content}))"),
    })


def log_missing(paper, logger, record_number):
    for field in ("title", "authors", "journal", "year", "detail_url", "abstract", "keywords", "citation_count", "volume", "issue", "pages", "doi", "issn", "cn_number", "download_count"):
        if getattr(paper, field) is None:
            logger.warning("Record %s: %s unavailable; exported as NA", record_number, field)
