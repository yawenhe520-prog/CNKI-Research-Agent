from app.journal_metrics import JournalCache, JournalMetric, match_journal, normalize_journal_name
from app.models import Paper


def paper(**kwargs):
    return Paper(search_topic="测试", search_keywords="NA", **kwargs)


def metric(**kwargs):
    return JournalMetric(**({"journal_name": "测试期刊", "source_url": "https://navi.cnki.net/knavi/journals/TEST/detail"} | kwargs))


def test_normalization_is_conservative():
    assert normalize_journal_name(" ＡＢＣ （ 教育 ） ") == normalize_journal_name("ABC(教育)")
    assert normalize_journal_name("教育(社会科学版)") != normalize_journal_name("教育(自然科学版)")


def test_identifier_priority_and_conflicts():
    a = metric(issn="1234-567X", cn_number="11-1234/G4")
    assert match_journal(paper(journal=" 测试期刊 ", issn=a.issn), [a])[1] == "matched_issn"
    assert match_journal(paper(journal="测试期刊", cn_number=a.cn_number), [a])[1] == "matched_cn"
    assert match_journal(paper(journal="测试期刊", issn="9999-9999"), [a]) == (None, "uncertain")
    assert match_journal(paper(journal="测试期刊(中)", issn=a.issn), [a]) == (None, "uncertain")


def test_fuzzy_never_copies_metrics():
    a = metric(journal_name="International Education Economics")
    assert match_journal(paper(journal="International Education Economic"), [a]) == (None, "uncertain")
    assert match_journal(paper(journal="桥梁工程"), [a]) == (None, "unavailable")


def test_year_aware_cache_preserves_missing_and_zero(tmp_path):
    cache = JournalCache(tmp_path / "journal_metrics.csv")
    cache.put(metric(impact_factor_year=2024, composite_impact_factor=0))
    cache.put(metric(impact_factor_year=2025, comprehensive_impact_factor=1.2))
    cache = JournalCache(cache.path)
    old, status = cache.find(paper(journal="测试期刊", year=2024))
    assert status == "matched_name" and old.composite_impact_factor == 0
    latest, _ = cache.find(paper(journal="测试期刊", year=2026))
    assert latest.impact_factor_year == 2025 and latest.composite_impact_factor is None
    assert latest.is_cssci is None and "NA" in cache.path.read_text(encoding="utf-8-sig")


def test_ambiguous_exact_match_is_not_guessed():
    assert match_journal(paper(journal="测试期刊"), [metric(issn="1234-567X"), metric(issn="9999-9999")]) == (None, "uncertain")


def test_observed_factor_labels_and_years():
    from app.journal_metrics import apply_metric, parse_journal_observation
    observed = {"journal_name": "人口与经济", "entries": [
        {"label": "ISSN", "value": "1000-4149"},
        {"label": "(2025版)复合影响因子", "value": "6.866"},
        {"label": "(2025版)综合影响因子", "value": "3.902"}],
        "badges": [{"text": "CSSCI", "title": "来源期刊(2021-2022)"}, {"text": "北大核心"}]}
    item = parse_journal_observation(observed, "https://navi.cnki.net/knavi/detail")
    p = paper(journal=item.journal_name, year=2026)
    apply_metric(p, item, "matched_name")
    assert (p.composite_impact_factor, p.comprehensive_impact_factor, p.impact_factor_year) == (6.866, 3.902, 2025)
    assert p.impact_factor_type == "latest_available" and p.issn == "1000-4149"
    assert p.is_cssci is True and p.is_pkucore is True and p.is_cscd is None
    assert "2021-2022" in p.classification_evidence
    p.year = 2025
    apply_metric(p, item, "matched_name")
    assert p.impact_factor_type == "publication_year"


def test_missing_and_unyearmarked_factors_remain_na():
    from app.journal_metrics import parse_journal_observation
    item = parse_journal_observation({"journal_name": "测试", "entries": [{"label": "复合影响因子", "value": "4.2"}], "badges": []}, "https://navi.cnki.net/knavi/detail")
    assert item.composite_impact_factor is None and item.impact_factor_year is None
    assert item.is_cssci is None and item.is_pkucore is None


def test_cssci_extended_is_not_main_cssci_and_conflicting_years_are_flagged():
    from app.journal_metrics import parse_journal_observation
    item = parse_journal_observation({"journal_name": "测试", "badges": [{"text": "CSSCI扩展版"}], "entries": [
        {"label": "(2025版)复合影响因子", "value": "2.1"}, {"label": "(2024版)综合影响因子", "value": "1.1"}]}, "https://navi.cnki.net/knavi/detail")
    assert item.is_cssci_extended is True and item.is_cssci is None
    assert item.composite_impact_factor is None and item.journal_metric_match_status == "uncertain"


def test_retrieval_uses_real_header_selectors_and_reuses_cache(monkeypatch,tmp_path):
    from unittest.mock import Mock
    from app import journal_metrics as jm
    from app.models import Settings
    from tests.test_search import matches,node
    page,context,guard=Mock(),Mock(),Mock()
    context.new_page.return_value=page
    page.url='https://navi.cnki.net/knavi/detail?journal=synthetic'
    heading=node()
    heading.evaluate.return_value='测试期刊'
    entries=[]
    for label,value in [('ISSN','1234-567X'),('(2025版)复合影响因子','2.4'),('(2025版)综合影响因子','1.3')]:
        row=node()
        lab,val=node(),node()
        lab.inner_text.return_value,val.inner_text.return_value=label,value
        lab.count.return_value=val.count.return_value=1
        row.locator.side_effect=lambda selector,lab=lab,val=val:lab if selector=='label' else val
        entries.append(row)
    badge=node()
    badge.inner_text.return_value='北大核心'
    badge.get_attribute.return_value='期刊收录来源'
    page.locator.side_effect=lambda selector:{jm.JOURNAL_TITLE:heading,jm.JOURNAL_ENTRIES:matches(*entries),jm.JOURNAL_BADGES:matches(badge)}[selector]
    page.get_by_role.return_value.is_visible.return_value=False
    monkeypatch.setattr('app.browser.navigate',Mock())
    cache=jm.JournalCache(tmp_path/'cache.csv')
    first=paper(journal='测试期刊',year=2026,journal_source_url=page.url)
    jm.enrich_journal(context,guard,first,cache,Settings(),Mock())
    assert first.composite_impact_factor==2.4 and first.is_pkucore is True
    assert first.is_cssci is None
    second=paper(journal='测试期刊',year=2025)
    jm.enrich_journal(context,guard,second,cache,Settings(),Mock())
    assert second.impact_factor_type=='publication_year'
    context.new_page.assert_called_once()
    guard.check.assert_called()
    guard.delay.assert_called()
    page.close.assert_called_once()


def test_uncertain_match_clears_stale_metrics():
    from app.journal_metrics import apply_metric
    p=paper(composite_impact_factor=8,is_cssci=True)
    apply_metric(p,None,'uncertain')
    assert p.composite_impact_factor is None and p.is_cssci is None
