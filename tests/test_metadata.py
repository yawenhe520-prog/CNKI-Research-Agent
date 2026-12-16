import csv
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

from app import selectors as S
from app.exporter import FIELDS, export_results
from app.models import Paper
from app.parser import apply_detail, enrich_detail, parse_identifier, parse_record, parse_source_line
from tests.test_core import query
from tests.test_search import matches, node


def paper(**kwargs):
    return Paper(search_topic="Synthetic topic", search_keywords="Synthetic keyword", **kwargs)


@pytest.mark.parametrize("line,expected", [
    ("商业观察 . 2026 ,12 (23) : 91-94 查看该刊数据库收录来源", {"journal": "商业观察", "year": 2026, "volume": "12", "issue": "23", "pages": "91-94"}),
    ("中国市场 . 2026 (22) : 5-8 查看该刊数据库收录来源", {"journal": "中国市场", "year": 2026, "volume": None, "issue": "22", "pages": "5-8"}),
    ("Synthetic . 2024, 3 (S1): 1-5,9", {"journal": "Synthetic", "year": 2024, "volume": "3", "issue": "S1", "pages": "1-5,9"}),
])
def test_observed_bibliographic_line_formats(line, expected):
    assert parse_source_line(line) == expected


def test_no_year_inference_from_abstract_or_online_release():
    record = paper()
    apply_detail(record, {"abstract": "Synthetic study covers 2020-2026.", "source": "Online release 2026-08-18", "labels": [{"label": "在线公开时间：", "value": "2026-08-18"}]})
    assert record.year is None and record.volume is None and record.pages is None


def test_newspaper_doi_does_not_fabricate_abstract_volume_or_journal_identifier():
    record = paper(title="Newspaper article", journal="Observed newspaper", year=2026)
    apply_detail(record, {"source": "中央级", "keywords": ["公共预算;"], "labels": [{"label": "DOI：", "value": "10.28273/n.cnki.synthetic.2026.001"}]})
    assert record.doi == "10.28273/n.cnki.synthetic.2026.001"
    assert record.abstract is None and record.volume is None and record.issue is None
    assert record.issn is None and record.cn_number is None
    assert record.journal == "Observed newspaper" and record.year == 2026


def test_explicit_metadata_and_labels_populate_only_observed_fields():
    record = paper(title="Synthetic article", year=2024)
    apply_detail(record, {
        "authors": ["Author A", "Author B"], "abstract": "Observed synthetic abstract.",
        "keywords": ["term A;", "term B;"],
        "source": "Synthetic journal . 2024 ,12 (3) : 4-9",
        "labels": [{"label": "DOI：", "value": "10.1234/synthetic.2024"}, {"label": "ISSN：", "value": "1234-567X"}, {"label": "CN号：", "value": "11-1234/G4"}],
    })
    assert (record.authors, record.first_author) == ("Author A; Author B", "Author A")
    assert record.keywords == "term A; term B"
    assert (record.volume, record.issue, record.pages) == ("12", "3", "4-9")
    assert (record.doi, record.issn, record.cn_number) == ("10.1234/synthetic.2024", "1234-567X", "11-1234/G4")
    assert record.citation_count is None and record.download_count is None


def test_citation_meta_fallback_preserves_result_metadata():
    record = paper(title="Result title", journal="Result journal", year=2023)
    values = [("citation_title", "Other title"), ("citation_journal_title", "Other journal"), ("citation_publication_date", "2024-01-01"), ("citation_author", "Author A"), ("citation_author", "Author B"), ("citation_volume", "9"), ("citation_issue", "2"), ("citation_firstpage", "7"), ("citation_lastpage", "11"), ("citation_doi", "https://doi.org/10.1234/synthetic"), ("citation_issn", "1234-567X"), ("citation_abstract", "Synthetic abstract"), ("citation_keywords", "term A; term B")]
    apply_detail(record, {"metadata": [{"name": name, "content": value} for name, value in values]})
    assert (record.title, record.journal, record.year) == ("Result title", "Result journal", 2023)
    assert (record.volume, record.issue, record.pages) == ("9", "2", "7-11")
    assert record.doi == "10.1234/synthetic" and record.abstract == "Synthetic abstract"
    assert record.first_author == "Author A"


def test_ambiguous_identifiers_remain_missing():
    record = paper()
    apply_detail(record, {"labels": [{"label": "DOI", "value": "10.1234/one"}, {"label": "DOI", "value": "10.1234/two"}], "metadata": [{"name": "citation_issn", "content": "1234-567X"}, {"name": "citation_issn", "content": "2345-678X"}]})
    assert record.doi is None and record.issn is None


@pytest.mark.parametrize("field,value", [("doi", "No DOI"), ("issn", "unknown"), ("cn_number", "000"), ("doi", "Reference: 10.1234/other-article"), ("cn_number", "NA")])
def test_invalid_identifiers_are_not_guessed(field, value):
    assert parse_identifier(field, value) is None


def test_result_download_count_is_distinct_from_citations():
    result = parse_record(["题名", "下载", "被引"], ["Synthetic article", "1,234", "0"], query(), "https://example.invalid/article")
    assert result.download_count == 1234 and result.citation_count == 0
    result = parse_record(["题名", "下载", "被引"], ["Synthetic article", "1.2万", ""], query(), None)
    assert result.download_count is None and result.citation_count is None


def test_rendered_detail_selectors_ignore_hidden_duplicates():
    page = Mock()
    observed = {S.DETAIL_TITLE: "Synthetic title", S.DETAIL_AUTHORS: "Author A", S.DETAIL_ABSTRACT: "Synthetic abstract", S.DETAIL_KEYWORDS: "term;", S.DETAIL_SOURCE: "Synthetic journal . 2024 (2) : 7-11"}
    locators = {}
    for selector, text in observed.items():
        hidden, visible = node(False), node()
        hidden.inner_text.return_value = "Hidden misleading value"
        visible.inner_text.return_value = text
        visible.evaluate.return_value = text
        locators[selector] = matches(hidden, visible)
    label, value, row = node(), node(), node()
    label.inner_text.return_value, value.inner_text.return_value = "DOI：", "10.1234/synthetic"
    row.locator.side_effect = lambda selector: matches(label) if selector == S.DETAIL_LABEL else matches(value)
    locators[S.DETAIL_LABEL_ROWS] = matches(row)
    locators[S.DETAIL_METADATA] = Mock()
    locators[S.DETAIL_METADATA].evaluate_all.return_value = []
    page.locator.side_effect = lambda selector: locators[selector]
    record = paper()
    enrich_detail(page, record)
    assert record.abstract == "Synthetic abstract" and record.doi == "10.1234/synthetic"
    assert record.authors == "Author A" and record.first_author == "Author A"
    assert record.year == 2024 and record.volume is None
    page.get_by_text.assert_not_called()


def test_extended_exports_preserve_old_columns_and_missing_values(tmp_path):
    record = paper(title="Synthetic", volume="03", issue="S1", pages="7-11", doi="10.1234/synthetic", download_count=0)
    csv_path, xlsx_path = export_results([record], tmp_path)
    assert FIELDS[:12] == ["title", "authors", "first_author", "journal", "year", "keywords", "abstract", "citation_count", "detail_url", "search_topic", "search_keywords", "retrieved_at"]
    with csv_path.open(encoding="utf-8-sig") as stream:
        row = next(csv.DictReader(stream))
    assert row["issn"] == row["cn_number"] == "NA"
    assert row["download_count"] == "0" and row["citation_count"] == "NA"
    workbook = load_workbook(xlsx_path)
    sheet = workbook["Literature"]
    values = {name: sheet.cell(2, index + 1).value for index, name in enumerate(FIELDS)}
    assert values["volume"] == "03" and values["download_count"] == 0
    assert values["doi"] == "10.1234/synthetic" and values["issn"] == "NA"
    workbook.close()


def test_conflicting_label_and_meta_are_flagged_for_manual_review():
    record=paper(doi='10.1234/one')
    apply_detail(record, {'metadata':[{'name':'citation_doi','content':'10.1234/two'}]})
    assert record.doi is None and 'DOI冲突' in record.metadata_issues


def test_affiliations_and_keyword_provenance():
    record=parse_record(['篇名'],['Synthetic'],query(),None)
    apply_detail(record,{'affiliations':['Observed University','Observed University']})
    assert record.author_affiliations=='Observed University'
    assert record.user_keywords=='; '.join(query().user_keywords)
    assert record.generated_keywords is None
