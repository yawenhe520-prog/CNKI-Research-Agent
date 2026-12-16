import pytest
from app.models import Paper, SearchQuery
from app.scoring import score_relevance, score_priority, score_paper


def paper(**kwargs):
    return Paper(search_topic="财政教育支出与人力资本", search_keywords="NA", **kwargs)


def query(**kwargs):
    return SearchQuery(research_topic="财政教育支出与人力资本", year_start=2020, year_end=2026, **kwargs)


@pytest.mark.parametrize("title", ["桥梁抗震", "初中数学教学", "城市交通可达性"])
def test_unrelated_is_lower_than_topic_related(title):
    q = query(user_keywords=["政府教育投入", "教育财政", "经济增长"])
    related = paper(title="政府教育投入与人力资本积累", abstract="研究教育财政支出、政府教育投入对人力资本积累和经济增长的影响。")
    unrelated = paper(title=title, abstract=title + "的理论与应用研究")
    high, _ = score_relevance(related, q)
    low, reason = score_relevance(unrelated, q)
    assert high > 65 and low < 20 and high > low + 40
    assert "缺乏主题依据" in reason


def test_topic_dominates_user_and_generated_keywords():
    q = query(user_keywords=["经济增长"], generated_keywords=["桥梁抗震"])
    core = paper(title="财政教育支出与人力资本")
    user_only = paper(title="经济增长")
    generated_only = paper(title="桥梁抗震")
    assert score_relevance(core, q)[0] > score_relevance(user_only, q)[0] > score_relevance(generated_only, q)[0]


def test_reason_only_describes_observed_hits():
    q = query()
    p = paper(title="财政教育支出与人力资本", abstract=None)
    score_paper(p, q)
    assert p.relevance_score == 100
    assert "标题命中" in p.relevance_reason and "摘要缺失" in p.relevance_reason
    assert "摘要命中" not in p.relevance_reason


def test_missing_if_renormalizes_not_zero():
    p = paper(relevance_score=80, year=2026, citation_count=0)
    assert score_priority(p, 2026) == round((80 * .5 + 0 * .15 + 100 * .1) / .75, 1)
    p.composite_impact_factor = 0
    assert score_priority(p, 2026) == 50
    p.citation_count = None
    p.year = None
    p.composite_impact_factor = None
    assert score_priority(p, 2026) == 80


def test_priority_dimensions_bounded_and_dynamic():
    p = paper(relevance_score=100, year=2026, citation_count=100000, composite_impact_factor=100)
    assert 0 <= score_priority(p, 2026) <= 100
    assert score_priority(p, 2027) < score_priority(p, 2026)
    assert score_priority(paper(), 2026) is None
