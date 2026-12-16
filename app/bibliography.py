"""BibTeX from real metadata, with stable keys and no inferred pinyin."""
import hashlib
import re

from app.download_store import valid_stored_file


def bib_escape(value):
    translations = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "%": r"\%",
                    "&": r"\&", "_": r"\_", "#": r"\#", "$": r"\$", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(translations.get(char, char) for char in re.sub(r"\s+", " ", str(value)).strip())


def citation_key(paper):
    author = paper.first_author or ""
    if author.isascii() and re.search(r"[A-Za-z]", author):
        surname = author.split(",", 1)[0].strip() if "," in author else author.split()[-1]
        words = re.findall(r"[A-Za-z]+", paper.title or "")[:3]
        if words:
            return re.sub(r"[^A-Za-z0-9]", "", surname.title() + str(paper.year or "") + "".join(word.title() for word in words))
    identity = paper.paper_id or hashlib.sha256((paper.title or "").encode()).hexdigest()[:20]
    return "cnki" + re.sub(r"[^A-Za-z0-9]", "", identity)


def suffix(index):
    result = ""
    while index >= 0:
        result = chr(ord("a") + index % 26) + result
        index = index // 26 - 1
    return result


def export_bibtex(task, selected_papers, manifest):
    papers = [paper for paper in selected_papers
              if manifest.get(paper.paper_id, {}).get("download_status") in {"downloaded", "already_exists"}
              and valid_stored_file(manifest[paper.paper_id])]
    bases = [citation_key(paper) for paper in papers]
    counts, blocks = {}, []
    for paper, base in sorted(zip(papers, bases), key=lambda item: (item[1], item[0].paper_id)):
        key = base
        if bases.count(base) > 1:
            key += suffix(counts.get(base, 0))
            counts[base] = counts.get(base, 0) + 1
        values = {
            "author": " and ".join(part.strip() for part in re.split(r"[;；]", paper.authors or "") if part.strip()),
            "title": paper.title, "journal": paper.journal, "year": paper.year, "volume": paper.volume,
            "number": paper.issue, "pages": paper.pages, "doi": paper.doi, "url": paper.detail_url,
        }
        fields = [f"  {name} = {{{bib_escape(value)}}}" for name, value in values.items() if value is not None and str(value).strip() not in {"", "NA"}]
        blocks.append("@article{" + key + ",\n" + ",\n".join(fields) + "\n}")
    path = task / "references.bib"
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)
    return path
