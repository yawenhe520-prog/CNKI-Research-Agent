from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from agent import build_parser, collect_query, main
from app.models import SearchQuery, Settings


def query(**kwargs):
    return SearchQuery(research_topic="财政教育支出", year_start=2020, year_end=2026, **kwargs)


def test_topic_is_required_when_other_keywords_are_supplied():
    result = query(user_keywords=["影子教育", "义务教育"])
    assert result.expression == '"财政教育支出" * ("影子教育" + "义务教育")'
    assert result.readable_expression == '"财政教育支出" AND ("影子教育" OR "义务教育")'


def test_blank_keywords_search_topic_without_fabricating_keywords():
    result = query()
    assert result.expression == '"财政教育支出"'
    assert result.user_keywords == result.generated_keywords == []


def test_synonyms_are_explicit_and_keep_topic():
    result = query(user_keywords=["财政教育支出", "教育财政", "公共教育支出"], keyword_mode="synonyms")
    assert result.expression == '"财政教育支出" + "教育财政" + "公共教育支出"'
    assert result.readable_expression == '"财政教育支出" OR "教育财政" OR "公共教育支出"'
    assert query(user_keywords=result.user_keywords).expression == '"财政教育支出" * ("教育财政" + "公共教育支出")'


def test_duplicates_removed_without_losing_keyword_provenance():
    result = query(user_keywords=[" 义务教育 ", "义务教育"], generated_keywords=["义务教育", "教育投入"])
    assert result.expression == '"财政教育支出" * ("义务教育" + "教育投入")'
    assert result.user_keywords == ["义务教育"]
    assert result.generated_keywords == ["义务教育", "教育投入"]


def test_operators_inside_terms_remain_literal():
    result = query(user_keywords=["A+B", "AND (x)", 'double"quote'])
    assert '"A+B"' in result.expression and '"AND (x)"' in result.readable_expression
    assert "'double\"quote'" in result.expression


@pytest.mark.parametrize("value", ["", "  ", "both'\"quotes", "term\nterm", "x" * 121])
def test_invalid_topic_is_rejected(value):
    with pytest.raises(ValidationError):
        SearchQuery(research_topic=value, year_start=2020, year_end=2026)


def test_legacy_query_keys_load_but_new_keys_are_saved():
    result = SearchQuery(topic="Legacy", keywords=["term"], year_start=2020, year_end=2026)
    assert result.expression == '"Legacy" * "term"'
    assert "topic" not in result.model_dump()
    assert result.model_dump()["research_topic"] == "Legacy"


def test_cli_synonym_mode_and_blank_keyword_provenance():
    args = build_parser().parse_args(["search", "--topic", "Topic", "--keywords", "", "--keyword-mode", "synonyms", "--year-start", "2020", "--year-end", "2026", "--max-results", "5"])
    result = collect_query(args, Settings(), lambda _: "")
    assert result.user_keywords == [] and result.generated_keywords == []
    assert result.keyword_mode == "synonyms"


def test_confirmation_shows_exact_query_and_cancel_prevents_browser(monkeypatch, tmp_path, capsys):
    import app.search as search
    from app.session import profile_path
    state = tmp_path / "synthetic-state"
    state.touch()
    profile_path(state).mkdir()
    (profile_path(state) / ".agent_initialized").touch()
    monkeypatch.setattr("agent.STATE_PATH", state)
    monkeypatch.setattr("agent.setup_logging", Mock())
    monkeypatch.setattr("agent.load_settings", lambda: Settings(browser_mode="playwright"))
    answers = iter(["", "", "", "", "", "", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    run = Mock()
    monkeypatch.setattr(search, "run_search", run)
    assert main(["search", "--dry-run", "--topic", "财政教育支出", "--keywords", "影子教育,义务教育", "--year-start", "2020", "--year-end", "2026", "--max-results", "5"]) == 0
    output = capsys.readouterr().out
    for text in ("Research topic:", "User keywords:", "Generated keywords: []", '"财政教育支出" AND ("影子教育" OR "义务教育")', '"财政教育支出" * ("影子教育" + "义务教育")'):
        assert text in output
    run.assert_not_called()


def test_explicit_dry_run_cap_and_normal_limit(capsys):
    prompts = []
    answers = iter(["测试", "", "2020", "2026"] + [""] * 6 + ["7"])
    args = build_parser().parse_args(["search", "--dry-run"])
    result = collect_query(args, Settings(), lambda prompt: prompts.append(prompt) or next(answers))
    assert "最终希望得到多少篇合格论文 [50]: " in prompts
    assert result.target_qualified_results == 7 and result.limit == 5
    assert "Requested qualified target: 7\nEffective qualified target: 5" in capsys.readouterr().out
    assert query(max_results=100).limit == 100
