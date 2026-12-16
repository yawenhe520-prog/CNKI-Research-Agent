"""Deterministic lexical relevance and separate reading-priority scores; no API."""
import math
import re
import unicodedata
from datetime import datetime


def normalized(text):
    return re.sub(r"[^\w\u4e00-\u9fff]", "", unicodedata.normalize("NFKC", text or "").casefold())


def term_coverage(term, text):
    term, text = normalized(term), normalized(text)
    if not term or not text:
        return 0.0
    if term in text:
        return 1.0
    if len(term) < 2:
        return 0.0
    grams = {term[i:i + 2] for i in range(len(term) - 1)}
    # Partial overlap cannot equal an exact phrase match.
    return .7 * sum(gram in text for gram in grams) / len(grams)


def topic_terms(topic):
    return [term.strip() for term in re.split(r"[与和及、，,;；]|\b(?:and|versus)\b", topic, flags=re.I) if term.strip()]


def score_relevance(paper, query):
    fields = [("标题", paper.title, 1.0), ("关键词", paper.keywords, .95), ("摘要", paper.abstract, .85)]

    def score(term):
        return max(term_coverage(term, text) * weight for _, text, weight in fields)

    terms = topic_terms(query.research_topic) or [query.research_topic]
    topic = sum(score(term) for term in terms) / len(terms)
    components = [(topic, .75)]
    for keywords, weight in ((query.user_keywords, .20), (query.generated_keywords, .05)):
        if keywords:
            components.append((max(score(term) for term in keywords), weight))
    result = round(100 * sum(value * weight for value, weight in components) / sum(weight for _, weight in components), 1)
    # Additional keywords cannot rescue an absent research topic.
    result = min(result, round(100 * (.25 + .75 * topic), 1))
    evidence = []
    for name, text, _ in fields:
        exact = [term for term in terms if normalized(term) and normalized(term) in normalized(text)]
        if exact:
            evidence.append(f"{name}命中“{'、'.join(exact[:3])}”")
    if evidence:
        reason = "；".join(evidence) + "。"
        if topic < .6:
            reason += "核心主题覆盖有限。"
    else:
        reason = "未直接命中核心主题；" + ("仅有部分词组重合，相关性较弱。" if topic else "现有标题、关键词和摘要缺乏主题依据。")
    if not paper.abstract:
        reason += "摘要缺失，判断依据有限。"
    return result, reason


def weighted_available(dimensions):
    available = [(value, weight) for value, weight in dimensions if value is not None]
    return round(sum(value * weight for value, weight in available) / sum(weight for _, weight in available), 1) if available else None


def score_priority(paper, current_year=None):
    current_year = current_year or datetime.now().year
    journal = 100 * paper.composite_impact_factor / (paper.composite_impact_factor + 2) if paper.composite_impact_factor is not None else None
    citation = min(100, 100 * math.log1p(paper.citation_count) / math.log1p(100)) if paper.citation_count is not None else None
    recency = max(0, 100 - 10 * (current_year - paper.year)) if paper.year is not None and paper.year <= current_year else None
    return weighted_available([(paper.relevance_score, .50), (journal, .25), (citation, .15), (recency, .10)])


def score_paper(paper, query):
    paper.relevance_score, paper.relevance_reason = score_relevance(paper, query)
    paper.final_score = score_priority(paper)
