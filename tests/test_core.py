import csv
import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import yaml
from openpyxl import load_workbook
from pydantic import ValidationError

from agent import build_parser, collect_query, main
from app.browser import AccessGuard
from app.exporter import FIELDS, export_results
from app.models import Paper, SearchQuery, Settings
from app.parser import parse_count, parse_record, parse_year
from app.utils import UserStopped, create_task, parse_keywords, safe_filename, safe_url, write_private_json


def query(**overrides):
    return SearchQuery(**({"topic": "测试主题", "keywords": ["测试词甲", "测试词乙"], "year_start": 2020, "year_end": 2026} | overrides))


@pytest.mark.parametrize("value", ['a/b:c*?"<>|\\\n', "../../", "CON", "中文" * 200])
def test_filename_is_safe_and_bounded(value):
    result = safe_filename(value)
    assert result and result not in {".", "..", "CON"}
    assert not any(char in result for char in '/\\:*?"<>|\n')
    assert len(result.encode("utf-8")) <= 151


def test_task_directories_do_not_overwrite(tmp_path):
    search = query(created_at=datetime(2026, 9, 16, 12, 0, 0))
    first, second = create_task(search, tmp_path), create_task(search, tmp_path)
    assert first != second and first.is_dir() and second.is_dir()
    saved = yaml.safe_load((second / "query.yaml").read_text())
    assert saved["user_keywords"] == search.user_keywords
    assert saved["research_topic"] == search.research_topic
    assert saved["generated_keywords"] == []
    assert saved["year_start"] == 2020
    assert saved["search_expression"] == search.expression


@pytest.mark.parametrize("start,end", [(2026, 2020), (999, 2020), (2020, datetime.now().year + 1)])
def test_invalid_year_ranges(start, end):
    with pytest.raises(ValidationError):
        query(year_start=start, year_end=end)


def test_dynamic_cli_input_and_dry_run_limit():
    args = build_parser().parse_args(["search", "--dry-run"])
    answers = iter(["任意测试主题", "测试甲，测试乙,测试甲", "2020", "2026"] + [""] * 7)
    result = collect_query(args, Settings(), lambda _: next(answers))
    assert result.topic == "任意测试主题"
    assert result.keywords == ["测试甲", "测试乙"]
    assert result.target_qualified_results == 50 and result.limit == result.candidate_limit == 5
    assert query(dry_run=True, max_results=2).limit == 2


def test_interactive_invalid_years_are_reprompted():
    args = build_parser().parse_args(["search"])
    answers = iter(["测试", "", "2026", "2020", "测试", "", "2020", "2026"] + [""] * 6 + ["5"])
    result = collect_query(args, Settings(), lambda _: next(answers))
    assert result.year_start == 2020 and result.target_qualified_results == 5


def test_cli_parameters():
    args = build_parser().parse_args(["search", "--topic", "Topic", "--keywords", "term A,term B", "--year-start", "2020", "--year-end", "2026", "--max-results", "3", "--dry-run"])
    result = collect_query(args, Settings(), lambda _: "")
    assert result.limit == 3 and result.expression == '"Topic" * ("term A" + "term B")'


def test_keywords_quotes_and_length():
    assert parse_keywords(" ,， ") == []
    assert query(keywords=["a+b"]).expression == '"测试主题" * "a+b"'
    with pytest.raises(ValidationError):
        query(keywords=["a" * 121])
    with pytest.raises(ValidationError):
        query(keywords=['both\'"quotes'])


def test_export_chinese_missing_zero_and_formulas(tmp_path):
    paper = Paper(title="=SUM(1,1)", authors="测试作者甲; 测试作者乙", first_author="测试作者甲", journal="测试期刊", year=2024, citation_count=0, detail_url="https://example.invalid/article/1", search_topic="测试主题", search_keywords="测试甲; 测试乙")
    csv_path, xlsx_path = export_results([paper], tmp_path)
    assert csv_path.read_bytes().startswith(b"\xef\xbb\xbf")
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        row = next(csv.DictReader(stream))
    assert row["authors"] == paper.authors
    assert row["abstract"] == "NA" and row["citation_count"] == "0"
    assert row["title"] == "'=SUM(1,1)"
    workbook = load_workbook(xlsx_path)
    sheet = workbook["Literature"]
    assert [cell.value for cell in sheet[1]] == FIELDS
    assert sheet.max_row == 2 and all(cell.font.bold for cell in sheet[1])
    assert sheet["A2"].value == "=SUM(1,1)" and sheet["A2"].data_type == "s"
    assert sheet["E2"].value == 2024 and sheet["H2"].value == 0
    assert sheet["G2"].value == "NA"
    assert sheet["I2"].hyperlink.target == paper.detail_url
    assert sheet.freeze_panes == "B2"
    workbook.close()


def test_empty_export_has_headers(tmp_path):
    csv_path, xlsx_path = export_results([], tmp_path)
    with csv_path.open(encoding="utf-8-sig") as stream:
        assert list(csv.reader(stream)) == [FIELDS]
    workbook = load_workbook(xlsx_path)
    assert workbook.active.max_row == 1
    workbook.close()


def test_headers_are_mapped_without_fixed_positions():
    record = parse_record(["序号", "发表时间", "来源", "篇名", "作者", "被引"], ["1", "2024-05-06", "测试期刊", "测试文章", "测试甲;测试乙", "0"], query(), "https://example.invalid/article")
    assert (record.year, record.journal, record.title) == (2024, "测试期刊", "测试文章")
    assert record.first_author == "测试甲" and record.citation_count == 0
    missing = parse_record(["篇名"], ["测试文章"], query(), None)
    assert missing.year is None and missing.citation_count is None


def test_counts_and_years_do_not_fabricate_missing_values():
    assert parse_year("2024-09-01") == 2024
    assert parse_year("NA") is None
    assert parse_count("1,234") == 1234
    assert parse_count("0") == 0
    assert parse_count("1.2万") is None
    assert parse_count("--") is None


def test_state_is_saved_privately(tmp_path):
    path = tmp_path / "browser_state.json"
    # Synthetic empty session: this is not evidence of a CNKI login.
    value = {"cookies": [], "origins": []}
    write_private_json(path, value)
    assert json.loads(path.read_text()) == value
    assert path.stat().st_mode & 0o777 == 0o600
    assert not path.with_suffix(".tmp").exists()


def test_logs_remove_url_credentials_and_query():
    assert safe_url("https://kns.cnki.net/search?session=test-only#fragment") == "https://kns.cnki.net/search"
    assert safe_url("https://example.invalid/private-route?session=test-only") == "https://example.invalid/[path omitted]"


@pytest.mark.parametrize("status", [403, 429])
def test_access_restriction_pauses_without_navigation(status):
    context, logger, page = Mock(), Mock(), Mock()
    guard = AccessGuard(context, logger, lambda _: "q")
    guard.on_response(SimpleNamespace(status=status, url="https://kns.cnki.net/search?private=test-only"))
    page.url = "https://kns.cnki.net/search"
    with pytest.raises(UserStopped):
        guard.check(page)
    page.goto.assert_not_called()
    page.reload.assert_not_called()
    page.bring_to_front.assert_called_once()


def test_continue_requires_human_input():
    calls = []
    guard = AccessGuard(Mock(), Mock(), lambda prompt: calls.append(prompt) or "")
    guard.reason = Mock(side_effect=["Security check", None])
    guard.check(Mock(url="https://kns.cnki.net/search"))
    assert len(calls) == 1


def test_missing_state_stops_before_collecting_query(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("agent.STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr("agent.collect_query", lambda *args: pytest.fail("Must request login first"))
    assert main(["search", "--dry-run", "--browser-mode", "playwright"]) == 1
    assert "python agent.py login" in capsys.readouterr().err


def test_configuration_rejects_unknown_keys_and_fast_access():
    with pytest.raises(ValidationError):
        Settings(unknown=True)
    with pytest.raises(ValidationError):
        Settings(request_delay_seconds=0)


@pytest.mark.parametrize("interrupt_after_first", [False, True])
def test_search_caps_dry_run_and_preserves_interrupted_records(monkeypatch, tmp_path, interrupt_after_first):
    import app.search as search
    from app import selectors as S

    context, guard, table, page = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.new_page.return_value = page
    page.url = "https://example.invalid/search"
    rows = MagicMock()
    rows.count.return_value = 20
    headers = Mock()
    headers.all_inner_texts.return_value = ["篇名", "作者", "来源", "发表时间", "被引"]
    headers.all.return_value = []
    table.locator.side_effect = lambda selector: headers if selector == S.TABLE_HEADERS else rows

    @contextmanager
    def session(*args):
        yield context, guard

    monkeypatch.setattr(search, "browser_session", session)
    monkeypatch.setattr(search, "create_task", lambda query: tmp_path)
    monkeypatch.setattr(search, "search_entry", lambda settings: "https://example.invalid/search")
    monkeypatch.setattr(search, "navigate", Mock())
    monkeypatch.setattr(search, "execute_search", lambda *args: table)
    monkeypatch.setattr(search, "apply_academic_filter", lambda *args: table)
    monkeypatch.setattr(search, "require_academic_results", Mock())
    monkeypatch.setattr(search, "confirm_native_filters", Mock())
    monkeypatch.setattr(search, "verify_native_filters", Mock())
    page.locator.return_value.inner_text.return_value = "共找到 20 条结果"
    monkeypatch.setattr(search, "enrich_journal", Mock())
    monkeypatch.setattr(search, "enrich_source_links", Mock())
    monkeypatch.setattr(search.SearchUI, "find", Mock())
    monkeypatch.setattr(search, "enrich_detail", Mock())
    counter = iter(range(20))
    monkeypatch.setattr(search, "extract_row", lambda *args: Paper(title="测试主题 测试词甲", journal="Synthetic journal", year=2024, detail_url=f"https://example.invalid/article/{next(counter)}", search_topic="Synthetic topic", search_keywords="Synthetic term"))
    if interrupt_after_first:
        guard.delay.side_effect = UserStopped("Synthetic manual stop")
        with pytest.raises(UserStopped):
            search.run_search(query(dry_run=True, target_qualified_results=5), Settings())
        expected = 0
        with (tmp_path / "audit/uncertain.csv").open(encoding="utf-8-sig") as stream:
            assert len(list(csv.DictReader(stream))) == 1
    else:
        search.run_search(query(dry_run=True, target_qualified_results=5), Settings())
        expected = 5
    with (tmp_path / "literature.csv").open(encoding="utf-8-sig") as stream:
        records = list(csv.DictReader(stream))
    assert len(records) == expected
    page.get_by_text.assert_not_called()  # No pagination in dry-run.
    assert (tmp_path / "literature.xlsx").is_file()
    status = "failed" if interrupt_after_first else "completed"
    assert status in (tmp_path / "search.log").read_text()
    saved = json.loads((tmp_path / "status.json").read_text())
    assert (saved["status"], saved["records"], saved["date_filter_status"]) == (status, expected, "not_attempted")
