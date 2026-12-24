"""Clients for the open bibliographic databases.

Each returns ``(records, total)``. ``total`` is what the database says matches; when the cap stops
the download short, the caller reports the difference instead of hiding it.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable

from ...settings import settings
from ..http import SourceError, get
from ..protocol import Search
from ..records import Record, is_preprint

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
OPENALEX = "https://api.openalex.org/works"
S2 = "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
ARXIV = "https://export.arxiv.org/api/query"


def _text(node: ET.Element | None) -> str:
    return "" if node is None else "".join(node.itertext()).strip()


def _ncbi(**params) -> dict:
    extra = {"email": settings.ncbi_email, "api_key": settings.ncbi_api_key, "tool": "radiomics-crew"}
    return {k: v for k, v in {**params, **extra}.items() if v is not None}


# -- PubMed ----------------------------------------------------------------------------------
def parse_pubmed(xml: str) -> list[Record]:
    out = []
    for art in ET.fromstring(xml).findall(".//PubmedArticle"):
        cit, data = art.find("MedlineCitation"), art.find("PubmedData")
        if cit is None:
            continue
        ids = {}
        if data is not None:  # not .//, which would also collect the ids of the cited references
            for node in data.findall("ArticleIdList/ArticleId"):
                ids[node.get("IdType")] = (node.text or "").strip()
        date = cit.findtext(".//JournalIssue/PubDate/Year") or cit.findtext(
            ".//JournalIssue/PubDate/MedlineDate"
        )
        authors = []
        for a in cit.findall(".//AuthorList/Author"):
            name = " ".join(x for x in (a.findtext("LastName"), a.findtext("Initials")) if x)
            authors.append(name or a.findtext("CollectiveName") or "")
        abstract = " ".join(
            f"{n.get('Label')}: {_text(n)}" if n.get("Label") else _text(n)
            for n in cit.findall(".//Abstract/AbstractText")
        )
        types = [_text(n) for n in cit.findall(".//PublicationTypeList/PublicationType")]
        corrections = {n.get("RefType") for n in cit.findall(".//CommentsCorrections")}
        out.append(
            Record(
                title=_text(cit.find(".//ArticleTitle")),
                abstract=abstract,
                authors=[a for a in authors if a],
                year=int(date[:4]) if date and date[:4].isdigit() else None,
                venue=cit.findtext(".//Journal/ISOAbbreviation") or cit.findtext(".//Journal/Title") or "",
                doi=ids.get("doi", ""),
                pmid=cit.findtext("PMID") or "",
                pmcid=ids.get("pmc", ""),
                pub_types=types,
                language=cit.findtext(".//Language") or "",
                retracted="Retracted Publication" in types or "RetractionIn" in corrections,
                preprint="Preprint" in types,
                sources=["pubmed"],
            )
        )
    return out


def search_pubmed(query: str, search: Search, cap: int) -> tuple[list[Record], int]:
    # ESearch serves at most the first 10,000 PubMed records
    r = get(f"{EUTILS}/esearch.fcgi", _ncbi(db="pubmed", term=query, retmode="json", retmax=min(cap, 9999)))
    result = r.json().get("esearchresult", {})
    if "ERROR" in result or "idlist" not in result:
        raise SourceError(f"PubMed rejected the query: {result.get('ERROR', 'no result')}")
    ids = result["idlist"]
    out: list[Record] = []
    for i in range(0, len(ids), 200):
        out += fetch_pubmed(ids[i : i + 200])
    return out, int(result["count"])


def fetch_pubmed(ids: list[str]) -> list[Record]:
    return parse_pubmed(
        get(f"{EUTILS}/efetch.fcgi", _ncbi(db="pubmed", id=",".join(ids), retmode="xml")).text
    )


# -- Europe PMC ------------------------------------------------------------------------------
def parse_europepmc(items: list[dict]) -> list[Record]:
    out = []
    for x in items:
        types = (x.get("pubTypeList") or {}).get("pubType") or []
        types = [types] if isinstance(types, str) else types
        urls = [
            u["url"]
            for u in (x.get("fullTextUrlList") or {}).get("fullTextUrl") or []
            if u.get("documentStyle") == "pdf" and u.get("availabilityCode") in {"OA", "F"}
        ]
        authors = [
            a.get("fullName") or a.get("collectiveName") or ""
            for a in (x.get("authorList") or {}).get("author") or []
        ]
        year = str(x.get("pubYear") or "")
        journal = ((x.get("journalInfo") or {}).get("journal") or {}) if x.get("journalInfo") else {}
        out.append(
            Record(
                title=x.get("title") or "",
                abstract=_strip_tags(x.get("abstractText") or ""),
                authors=[a for a in authors if a],
                year=int(year) if year.isdigit() else None,
                venue=journal.get("isoabbreviation") or journal.get("title") or "",
                doi=x.get("doi") or "",
                pmid=x.get("pmid") or "",
                pmcid=x.get("pmcid") or "",
                pub_types=types,
                language=x.get("language") or "",
                retracted=any("retracted publication" in t.lower() for t in types),
                preprint=x.get("source") == "PPR",
                pdf_urls=urls,
                sources=["europepmc"],
            )
        )
    return out


def _strip_tags(text: str) -> str:
    import re

    return re.sub(r"<[^>]+>", " ", text)


def search_europepmc(query: str, search: Search, cap: int) -> tuple[list[Record], int]:
    out, cursor, total = [], "*", 0
    while len(out) < cap:
        params = {
            "query": query,
            "format": "json",
            "resultType": "core",
            "synonym": "false",
            "pageSize": min(500, cap - len(out)),
            "cursorMark": cursor,
        }
        data = get(f"{EPMC}/search", params).json()
        if "hitCount" not in data:
            raise SourceError(f"Europe PMC rejected the query: {str(data)[:200]}")
        total = int(data["hitCount"])
        items = (data.get("resultList") or {}).get("result") or []
        out += parse_europepmc(items)
        following = data.get("nextCursorMark")
        if not items or not following or following == cursor:
            break
        cursor = following
    return out, total


# -- OpenAlex --------------------------------------------------------------------------------
_OA_FIELDS = (
    "id,ids,doi,title,abstract_inverted_index,authorships,publication_year,primary_location,"
    "locations,type,language,is_retracted,referenced_works"
)


def _uninvert(index: dict | None) -> str:
    if not index:
        return ""
    words = [(pos, word) for word, positions in index.items() for pos in positions]
    return " ".join(w for _, w in sorted(words))


def parse_openalex(items: list[dict], label: str = "openalex") -> list[Record]:
    out = []
    for x in items:
        ids, source = x.get("ids") or {}, ((x.get("primary_location") or {}).get("source") or {})
        locations = x.get("locations") or []
        arxiv = next((u for loc in locations if "arxiv.org" in (u := loc.get("landing_page_url") or "")), "")
        out.append(
            Record(
                title=x.get("title") or "",
                abstract=_uninvert(x.get("abstract_inverted_index")),
                authors=[
                    (a.get("author") or {}).get("display_name") or "" for a in x.get("authorships") or []
                ],
                year=x.get("publication_year"),
                venue=source.get("display_name") or "",
                doi=x.get("doi") or "",
                pmid=str(ids.get("pmid") or "").rsplit("/", 1)[-1],
                pmcid=str(ids.get("pmcid") or "").rsplit("/", 1)[-1],
                arxiv=arxiv,
                openalex=(x.get("id") or "").rsplit("/", 1)[-1],
                pub_types=[x["type"]] if x.get("type") else [],
                language=x.get("language") or "",
                retracted=bool(x.get("is_retracted")),
                preprint=x.get("type") == "preprint",
                pdf_urls=[loc["pdf_url"] for loc in locations if loc.get("is_oa") and loc.get("pdf_url")],
                sources=[label],
            )
        )
    return out


def _openalex_pages(params: dict, cap: int) -> tuple[list[dict], int]:
    if not settings.openalex_api_key:
        raise SourceError("OpenAlex needs OPENALEX_API_KEY (free at openalex.org/settings/api)")
    items, cursor, total = [], "*", 0
    while cursor and len(items) < cap:
        data = get(
            OPENALEX,
            {
                **params,
                "per_page": 100,
                "cursor": cursor,
                "select": _OA_FIELDS,
                "api_key": settings.openalex_api_key,
            },
        ).json()
        total = int(data["meta"]["count"])
        page = data.get("results") or []
        items += page
        cursor = data["meta"].get("next_cursor") if page else None
    return items[:cap], total


def search_openalex(query: str, search: Search, cap: int) -> tuple[list[Record], int]:
    params = {"search.title_and_abstract": query}
    if search.year_from or search.year_to:
        params["filter"] = f"publication_year:{search.year_from or 1900}-{search.year_to or 3000}"
    items, total = _openalex_pages(params, cap)
    return parse_openalex(items), total


def chase_citations(records: list[Record], cap: int = 5000) -> tuple[list[Record], int]:
    """Works cited by, and citing, the given records (OpenAlex)."""
    if not settings.openalex_api_key:
        raise SourceError("Citation chasing needs OPENALEX_API_KEY (free at openalex.org/settings/api)")
    backward: list[str] = []
    seeds: list[str] = []
    for r in records:
        key = r.openalex or (f"doi:{r.doi}" if r.doi else f"pmid:{r.pmid}" if r.pmid else "")
        if not key:
            continue
        try:
            work = get(
                f"{OPENALEX}/{key}", {"api_key": settings.openalex_api_key, "select": _OA_FIELDS}
            ).json()
        except SourceError as exc:
            if "HTTP 404" in str(exc):
                continue
            raise
        seeds.append(work["id"].rsplit("/", 1)[-1])
        backward += [w.rsplit("/", 1)[-1] for w in work.get("referenced_works") or []]
    items, total = [], 0
    unique = list(dict.fromkeys(backward))
    for i in range(0, len(unique), 100):
        page, n = _openalex_pages({"filter": "openalex_id:" + "|".join(unique[i : i + 100])}, 100)
        items += page
        total += n
    for i in range(0, len(seeds), 50):
        if len(items) >= cap:
            break
        page, n = _openalex_pages({"filter": "cites:" + "|".join(seeds[i : i + 50])}, cap - len(items))
        items += page
        total += n
    found = parse_openalex(items, "citation chasing")
    for r in found:
        r.found_by = "citation"
    return found, total


# -- Semantic Scholar ------------------------------------------------------------------------
def parse_semanticscholar(items: list[dict]) -> list[Record]:
    out = []
    for x in items:
        ids, journal = x.get("externalIds") or {}, x.get("journal") or {}
        pmc = str(ids.get("PubMedCentral") or "")
        pdf = (x.get("openAccessPdf") or {}).get("url")
        venue, doi, arxiv = (
            journal.get("name") or x.get("venue") or "",
            ids.get("DOI") or "",
            ids.get("ArXiv") or "",
        )
        out.append(
            Record(
                title=x.get("title") or "",
                abstract=x.get("abstract") or "",
                authors=[a.get("name") or "" for a in x.get("authors") or []],
                year=x.get("year"),
                venue=venue,
                doi=doi,
                pmid=str(ids.get("PubMed") or ""),
                pmcid=f"PMC{pmc}" if pmc and not pmc.startswith("PMC") else pmc,
                arxiv=arxiv,
                pub_types=x.get("publicationTypes") or [],
                preprint=is_preprint(doi, venue, arxiv),
                pdf_urls=[pdf] if pdf else [],
                sources=["semanticscholar"],
            )
        )
    return out


def search_semanticscholar(query: str, search: Search, cap: int) -> tuple[list[Record], int]:
    fields = "title,abstract,authors,year,venue,journal,externalIds,publicationTypes,openAccessPdf"
    params: dict = {"query": query, "fields": fields}
    if search.year_from or search.year_to:
        params["year"] = f"{search.year_from or ''}-{search.year_to or ''}"
    headers = {"x-api-key": settings.s2_api_key} if settings.s2_api_key else {}
    out, total = [], 0
    while len(out) < cap:
        data = get(S2, params, headers).json()
        total = int(data.get("total") or 0)
        out += parse_semanticscholar(data.get("data") or [])
        if not data.get("token") or not data.get("data"):
            break
        params["token"] = data["token"]
    return out[:cap], total


# -- arXiv -----------------------------------------------------------------------------------
_A = {
    "a": "http://www.w3.org/2005/Atom",
    "x": "http://arxiv.org/schemas/atom",
    "o": "http://a9.com/-/spec/opensearch/1.1/",
}


def parse_arxiv(xml: str) -> tuple[list[Record], int]:
    root = ET.fromstring(xml)
    out = []
    for e in root.findall("a:entry", _A):
        url = e.findtext("a:id", "", _A)
        if "/api/errors" in url:
            raise SourceError(f"arXiv rejected the query: {e.findtext('a:summary', '', _A)}")
        doi = e.findtext("x:doi", "", _A)
        published = bool(doi) and not is_preprint(doi, "", url)  # arXiv gives the DOI of the published paper
        out.append(
            Record(
                title=e.findtext("a:title", "", _A),
                abstract=e.findtext("a:summary", "", _A),
                authors=[n.text or "" for n in e.findall("a:author/a:name", _A)],
                year=int(e.findtext("a:published", "0000", _A)[:4]) or None,
                venue=(e.findtext("x:journal_ref", "", _A)) if published else "arXiv",
                doi=doi,
                arxiv=url,
                pub_types=[] if published else ["preprint"],
                preprint=not published,
                pdf_urls=[url.replace("/abs/", "/pdf/").replace("http://", "https://")],
                sources=["arxiv"],
            )
        )
    return out, int(root.findtext("o:totalResults", "0", _A))


def search_arxiv(query: str, search: Search, cap: int) -> tuple[list[Record], int]:
    out, total = [], 0
    while len(out) < cap:
        size = min(200, cap - len(out))
        page, total = parse_arxiv(
            get(
                ARXIV,
                {
                    "search_query": query,
                    "start": len(out),
                    "max_results": size,
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                },
            ).text
        )
        out += page
        if not page or len(out) >= total:
            break
    return out, total


CLIENTS: dict[str, Callable[[str, Search, int], tuple[list[Record], int]]] = {
    "pubmed": search_pubmed,
    "europepmc": search_europepmc,
    "openalex": search_openalex,
    "semanticscholar": search_semanticscholar,
    "arxiv": search_arxiv,
}
