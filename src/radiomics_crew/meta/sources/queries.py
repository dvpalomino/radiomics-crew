"""Translate the protocol's concept blocks into each database's own syntax.

Deterministic on purpose: the strategy printed in the report is the one that ran, and running it
again gives the same query.
"""

from __future__ import annotations

from ..protocol import Search


def _phrase(term: str) -> str:
    return f'"{term}"' if " " in term or "-" in term else term


def pubmed(s: Search) -> str:
    groups = []
    for c in s.concepts:
        # PubMed accepts truncation inside a quoted phrase as long as the field tag follows
        parts = [f"{_phrase(t)}[tiab]" for t in c.terms] + [f'"{m}"[mh]' for m in c.mesh]
        groups.append("(" + " OR ".join(parts) + ")")
    query = " AND ".join(groups)
    if s.year_from or s.year_to:
        query += f' AND ("{s.year_from or 1900}"[dp] : "{s.year_to or 3000}"[dp])'
    return query


def europepmc(s: Search) -> str:
    groups = []
    for c in s.concepts:
        parts = []
        for t in c.terms:
            # Europe PMC does not truncate inside quotes, so a truncated phrase becomes an AND of its words
            if "*" in t and " " in t:
                words = " AND ".join(t.replace("-", " ").split())
                parts += [f"TITLE:({words})", f"ABSTRACT:({words})"]
            else:
                parts += [f"TITLE:{_phrase(t)}", f"ABSTRACT:{_phrase(t)}"]
        groups.append("(" + " OR ".join(parts) + ")")
    query = " AND ".join(groups)
    if s.year_from or s.year_to:
        query += f" AND PUB_YEAR:[{s.year_from or 1900} TO {s.year_to or 3000}]"
    return query


def openalex(s: Search) -> str:
    # The default index is stemmed and takes no wildcards, so truncation is dropped
    return " AND ".join(
        "(" + " OR ".join(_phrase(t.replace("*", "")) for t in c.terms) + ")" for c in s.concepts
    )


def semanticscholar(s: Search) -> str:
    groups = []
    for c in s.concepts:
        terms = [t if "*" in t and " " not in t else _phrase(t.replace("*", "")) for t in c.terms]
        groups.append("(" + " | ".join(terms) + ")")
    return " + ".join(groups)


# arXiv indexes stemmed words ("repeatability" is stored as "repeat"), so "repeatab*" finds nothing there.
# The usual endings turn a truncated term back into words that it can stem.
_ENDINGS = ("", "e", "le", "ility", "ion", "ation")


def _arxiv_term(term: str) -> list[str]:
    term = term.replace("-", " ")
    if " " in term:
        value = f'"{term.replace("*", "")}"'
        return [f"ti:{value}", f"abs:{value}"]
    if term.endswith("*"):
        return [f"all:{term}"] + [f"all:{term[:-1]}{ending}" for ending in _ENDINGS]
    return [f"ti:{term}", f"abs:{term}"]


def arxiv(s: Search) -> str:
    groups = []
    for c in s.concepts:
        parts = [part for t in c.terms for part in _arxiv_term(t)]
        groups.append("(" + " OR ".join(parts) + ")")
    query = " AND ".join(groups)
    if s.year_from or s.year_to:
        query += f" AND submittedDate:[{s.year_from or 1991}01010000 TO {s.year_to or 2100}12312359]"
    return query


BUILDERS = {
    "pubmed": pubmed,
    "europepmc": europepmc,
    "openalex": openalex,
    "semanticscholar": semanticscholar,
    "arxiv": arxiv,
}


def build(database: str, search: Search) -> str:
    return search.raw_queries.get(database) or BUILDERS[database](search)
