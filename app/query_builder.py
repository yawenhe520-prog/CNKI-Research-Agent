"""Build a literal, topic-anchored CNKI subject expression."""


def unique_terms(terms):
    result, seen = [], set()
    for term in terms:
        term = term.strip()
        if not term:
            raise ValueError("Keywords must not be empty.")
        if term.casefold() not in seen:
            seen.add(term.casefold())
            result.append(term)
    return result


def quote_term(term):
    if any(char in term for char in "\r\n\x00"):
        raise ValueError("Search terms must be single-line literal text.")
    quote = '"' if '"' not in term else "'"
    if quote in term:
        raise ValueError("A search term cannot contain both single and double quotes.")
    return f"{quote}{term}{quote}"


def build_expression(topic, user_keywords, generated_keywords, mode):
    topic_term = quote_term(topic)
    keywords = [quote_term(word) for word in unique_terms(user_keywords + generated_keywords) if word.casefold() != topic.casefold()]

    def render(and_operator, or_operator):
        if not keywords:
            return topic_term
        if mode == "synonyms":
            return f" {or_operator} ".join([topic_term, *keywords])
        group = f" {or_operator} ".join(keywords)
        if len(keywords) > 1:
            group = f"({group})"
        return f"{topic_term} {and_operator} {group}"

    cnki, readable = render("*", "+"), render("AND", "OR")
    if len(cnki) > 120:
        raise ValueError("The CNKI search expression exceeds 120 characters. Use fewer or shorter terms.")
    return cnki, readable
