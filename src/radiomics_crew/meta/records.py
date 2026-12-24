"""Bibliographic records: one shape for every source, and deduplication."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from pydantic import BaseModel, Field


class Record(BaseModel):
    record_id: str = ""
    title: str
    abstract: str = ""
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    venue: str = ""
    doi: str = ""
    pmid: str = ""
    pmcid: str = ""
    arxiv: str = ""
    openalex: str = ""
    pub_types: list[str] = Field(default_factory=list)
    language: str = ""
    retracted: bool = False
    preprint: bool = False
    pdf_urls: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list, description="Databases that returned it")
    found_by: str = "database"  # database | import | citation

    def model_post_init(self, _ctx) -> None:
        self.doi = clean_doi(self.doi)
        self.pmid = re.sub(r"\D", "", self.pmid or "")
        self.pmcid = (self.pmcid or "").strip().upper()
        self.arxiv = clean_arxiv(self.arxiv) or arxiv_from_doi(self.doi)
        self.title = " ".join(re.sub(r"<[^>]+>", "", self.title or "").split()) or "(untitled)"
        self.abstract = " ".join((self.abstract or "").split())

    def cite(self) -> str:
        first = surname(self.authors[0]) if self.authors else "Anonymous"
        return f"{first}{' et al.' if len(self.authors) > 1 else ''} {self.year or 'n.d.'}"

    def reference(self) -> str:
        who = ", ".join(self.authors[:6]) + (", et al" if len(self.authors) > 6 else "")
        parts = [who or "Anonymous", self.title.rstrip("."), f"{self.venue or 'n.p.'}. {self.year or 'n.d.'}"]
        tail = f" doi:{self.doi}" if self.doi else (f" PMID:{self.pmid}" if self.pmid else "")
        return ". ".join(parts) + "." + tail


def clean_doi(value: str) -> str:
    value = (value or "").strip().lower()
    value = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", value)
    return value.rstrip(".") if value.startswith("10.") else ""


# arXiv, bioRxiv/medRxiv (both prefixes), Research Square, Preprints.org, SSRN, ChemRxiv, OSF
_PREPRINT_DOI = re.compile(
    r"10\.(48550/|1101/(\d{4}\.\d{2}\.\d{2}|\d{6})|64898/|21203/|20944/|2139/ssrn|26434/chemrxiv|31219/osf)"
)
_PREPRINT_VENUE = re.compile(
    r"\b(arxiv|biorxiv|medrxiv|research square|ssrn|preprints\.org|chemrxiv|corr)\b", re.I
)


def is_preprint(doi: str, venue: str, arxiv: str) -> bool:
    """Judge by where a paper appeared: its DOI first, then its venue.

    Volume fields cannot decide this, because some providers fill them with "abs/..." for arXiv papers.
    """
    doi = clean_doi(doi)
    if doi:
        return bool(_PREPRINT_DOI.match(doi))
    if _PREPRINT_VENUE.search(venue or ""):
        return True
    return bool(arxiv) and not venue


def clean_arxiv(value: str) -> str:
    m = re.search(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})", value or "", re.I)
    return m.group(1).lower() if m else ""


def arxiv_from_doi(doi: str) -> str:
    return clean_arxiv(doi.split("arxiv.", 1)[1]) if doi.startswith("10.48550/arxiv.") else ""


def surname(name: str) -> str:
    """'Smith J', 'Smith, John' and 'John Smith' all give 'Smith'."""
    name = name.strip()
    if "," in name:
        return name.split(",")[0].strip()
    parts = name.split()
    if len(parts) > 1 and re.fullmatch(r"[A-Z](?:[A-Z\-.]{0,4})", parts[-1]):
        return " ".join(parts[:-1])
    return parts[-1] if parts else name


def norm_title(title: str) -> str:
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _same_work(a: Record, b: Record) -> bool:
    """Fuzzy rule. Errs towards keeping two records: a missed duplicate is caught later, a wrong merge
    loses a study for good."""
    for key in ("pmid", "arxiv"):
        x, y = getattr(a, key), getattr(b, key)
        if x and y and x != y:
            return False
    if a.doi and b.doi and a.doi != b.doi and a.preprint == b.preprint:
        return False
    ta, tb = norm_title(a.title), norm_title(b.title)
    if not ta or not tb or ta == "untitled":
        return False
    if a.year and b.year and abs(a.year - b.year) > (2 if a.preprint != b.preprint else 1):
        return False
    # "Part I" and "Part II", or "IBSI 1" and "IBSI 2", differ by one token and are different papers
    if re.findall(r"\b(?:\d+|i{1,3}|iv|v)\b", ta) != re.findall(r"\b(?:\d+|i{1,3}|iv|v)\b", tb):
        return False
    authors = bool(a.authors and b.authors)
    same_first = authors and norm_title(surname(a.authors[0])) == norm_title(surname(b.authors[0]))
    if ta == tb:
        return same_first or not authors or len(ta.split()) >= 8
    return same_first and len(ta) > 30 and SequenceMatcher(None, ta, tb, autojunk=False).ratio() >= 0.94


def _merge(into: Record, other: Record) -> None:
    # The published version is the one of record; the preprint only fills gaps.
    if into.preprint and not other.preprint:
        for key in ("title", "venue", "year", "doi"):
            if getattr(other, key):
                setattr(into, key, getattr(other, key))
        into.preprint = False
    for key in ("pmid", "pmcid", "arxiv", "openalex", "doi", "year", "venue", "language"):
        if not getattr(into, key):
            setattr(into, key, getattr(other, key))
    if len(other.abstract) > len(into.abstract):
        into.abstract = other.abstract
    if len(other.authors) > len(into.authors):
        into.authors = other.authors
    into.retracted |= other.retracted
    for key in ("pub_types", "pdf_urls", "sources"):
        setattr(into, key, list(dict.fromkeys(getattr(into, key) + getattr(other, key))))


def deduplicate(
    records: list[Record], existing: list[Record] | None = None
) -> tuple[list[Record], list[dict]]:
    """Merge duplicates. Returns unique records, existing ones first with their ids, and the merge log."""
    unique: list[Record] = [r.model_copy(deep=True) for r in existing or []]
    index: dict[tuple[str, str], int] = {}
    by_block: dict[str, list[int]] = {}
    merges: list[dict] = []

    def register(i: int) -> None:
        r = unique[i]
        for key in ("doi", "pmid", "pmcid", "arxiv", "openalex"):
            if getattr(r, key):
                index[(key, getattr(r, key))] = i
        tokens = norm_title(r.title).split()
        for block in {" ".join(tokens[:3]), " ".join(sorted(tokens, key=lambda w: (-len(w), w))[:3])}:
            bucket = by_block.setdefault(block, [])
            if i not in bucket:
                bucket.append(i)

    for i in range(len(unique)):
        register(i)
    for r in records:
        hit, rule = None, ""
        for key in ("doi", "pmid", "pmcid", "arxiv", "openalex"):
            value = getattr(r, key)
            if value and (key, value) in index:
                hit, rule = index[(key, value)], key
                break
        if hit is None:
            tokens = norm_title(r.title).split()
            blocks = {" ".join(tokens[:3]), " ".join(sorted(tokens, key=lambda w: (-len(w), w))[:3])}
            for i in sorted({i for b in blocks for i in by_block.get(b, [])}):
                if _same_work(unique[i], r):
                    hit, rule = i, "title"
                    break
        if hit is None:
            unique.append(r.model_copy(deep=True))
            register(len(unique) - 1)
        else:
            merges.append({"kept": unique[hit].title, "merged": r.title, "rule": rule, "source": r.sources})
            _merge(unique[hit], r)
            register(hit)
    taken = [int(r.record_id[1:]) for r in unique if r.record_id]
    n = max(taken, default=0)
    for r in unique:
        if not r.record_id:
            n += 1
            r.record_id = f"R{n:05d}"
    return unique, merges
