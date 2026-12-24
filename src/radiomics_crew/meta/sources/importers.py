"""Read exports from databases without an open API: Embase, Scopus, Web of Science, IEEE Xplore.

Supports RIS, PubMed NBIB, BibTeX and CSV, which between them cover every export menu.
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from ..records import Record


def _year(text: str) -> int | None:
    m = re.search(r"\b(19|20)\d{2}\b", text or "")
    return int(m.group()) if m else None


def _tagged(text: str, pattern: str) -> list[dict[str, list[str]]]:
    """Shared reader for RIS and NBIB, including their continuation lines."""
    entries, entry, tag = [], {}, None
    for line in text.splitlines():
        m = re.match(pattern, line)
        if m:
            tag, value = m.group(1).strip(), m.group(2).strip()
            if tag in {"TY", "PMID"} and entry:
                entries.append(entry)
                entry = {}
            if tag == "ER":
                if entry:
                    entries.append(entry)
                entry, tag = {}, None
                continue
            entry.setdefault(tag, []).append(value)
        elif line.strip() and tag:
            entry[tag][-1] += " " + line.strip()
    if entry:
        entries.append(entry)
    return entries


def parse_ris(text: str, label: str) -> list[Record]:
    out = []
    for e in _tagged(text, r"^([A-Z][A-Z0-9])  - ?(.*)$"):

        def one(*tags: str, e=e) -> str:
            return next((e[t][0] for t in tags if e.get(t)), "")

        out.append(
            Record(
                title=one("TI", "T1", "CT"),
                abstract=one("AB", "N2"),
                authors=e.get("AU") or e.get("A1") or [],
                year=_year(one("PY", "Y1", "DA")),
                venue=one("JO", "T2", "JF", "JA"),
                doi=one("DO"),
                pmid=one("PM") if one("PM").isdigit() else "",
                language=one("LA"),
                pub_types=[one("M3")] if one("M3") else [],
                sources=[label],
                found_by="import",
            )
        )
    return out


def parse_nbib(text: str, label: str) -> list[Record]:
    out = []
    for e in _tagged(text, r"^([A-Z]{2,4}) *- (.*)$"):
        ids = " ".join(e.get("LID", []) + e.get("AID", []))
        doi = re.search(r"(10\.\S+) \[doi\]", ids)
        types = e.get("PT", [])
        out.append(
            Record(
                title=(e.get("TI") or [""])[0],
                abstract=(e.get("AB") or [""])[0],
                authors=e.get("AU", []),
                year=_year((e.get("DP") or [""])[0]),
                venue=(e.get("TA") or e.get("JT") or [""])[0],
                doi=doi.group(1) if doi else "",
                pmid=(e.get("PMID") or [""])[0],
                pmcid=(e.get("PMC") or [""])[0],
                language=(e.get("LA") or [""])[0],
                pub_types=types,
                retracted="Retracted Publication" in types,
                preprint="Preprint" in types,
                sources=[label],
                found_by="import",
            )
        )
    return out


def parse_bibtex(text: str, label: str) -> list[Record]:
    out = []
    for m in re.finditer(r"@(\w+)\s*\{", text):
        if m.group(1).lower() in {"comment", "string", "preamble"}:
            continue
        fields = _bibtex_fields(text, m.end())
        clean = {k: re.sub(r"[{}]", "", v).strip() for k, v in fields.items()}
        out.append(
            Record(
                title=clean.get("title", ""),
                abstract=clean.get("abstract", ""),
                authors=[a.strip() for a in re.split(r"\s+and\s+", clean.get("author", "")) if a.strip()],
                year=_year(clean.get("year") or clean.get("date") or ""),
                venue=clean.get("journal") or clean.get("booktitle") or "",
                doi=clean.get("doi", ""),
                pmid=clean.get("pmid", ""),
                arxiv=clean.get("eprint", ""),
                language=clean.get("language", ""),
                sources=[label],
                found_by="import",
            )
        )
    return out


def _bibtex_fields(text: str, pos: int) -> dict[str, str]:
    """Walk one entry by brace depth; a regular expression cannot follow nested braces."""
    comma = text.find(",", pos)
    fields: dict[str, str] = {}
    i = comma + 1 if comma != -1 else len(text)
    while i < len(text):
        m = re.compile(r"[\s,]*([\w-]+)\s*=\s*").match(text, i)
        if not m:
            break
        name, i = m.group(1).lower(), m.end()
        start = i
        if i < len(text) and text[i] in '{"':
            quoted, depth = text[i] == '"', 0
            i += 1
            while i < len(text):
                ch = text[i]
                if ch == "\\":
                    i += 2
                    continue
                if quoted and ch == '"' and depth == 0:
                    break
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    if not quoted and depth == 0:
                        break
                    depth -= 1
                i += 1
            fields[name] = " ".join(text[start + 1 : i].split())
            i += 1
        else:
            while i < len(text) and text[i] not in ",}\n":
                i += 1
            fields[name] = text[start:i].strip()
    return fields


_CSV = {
    "title": ("title", "article title", "document title"),
    "abstract": ("abstract",),
    "authors": ("authors", "author", "author names", "author full names"),
    "year": ("year", "publication year", "pubyear", "date"),
    "venue": ("source title", "journal", "publication title", "journal/book", "venue"),
    "doi": ("doi",),
    "pmid": ("pubmed id", "pmid", "medline pmid"),
    "language": ("language", "language of original document"),
    "type": ("document type", "publication type"),
}


def parse_csv(text: str, label: str) -> list[Record]:
    header = text.lstrip("\ufeff").split("\n", 1)[0]
    delimiter = max(",;\t", key=header.count)
    out = []
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=delimiter):
        low = {(k or "").strip().lower(): (v or "") for k, v in row.items() if isinstance(v, str)}
        got = {f: next((low[c] for c in cols if low.get(c)), "") for f, cols in _CSV.items()}
        if not got["title"]:
            continue
        sep = ";" if ";" in got["authors"] else ","
        out.append(
            Record(
                title=got["title"],
                abstract=got["abstract"],
                authors=[a.strip() for a in got["authors"].split(sep) if a.strip()],
                year=_year(got["year"]),
                venue=got["venue"],
                doi=got["doi"],
                pmid=got["pmid"],
                language=got["language"],
                pub_types=[got["type"]] if got["type"] else [],
                sources=[label],
                found_by="import",
            )
        )
    return out


def read_export(path: Path, label: str | None = None) -> list[Record]:
    label = label or path.stem
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    kind = path.suffix.lower()
    if kind == ".csv":
        records = parse_csv(text, label)
    elif kind in {".bib", ".bibtex"}:
        records = parse_bibtex(text, label)
    elif re.search(r"^PMID- ", text, re.M):
        records = parse_nbib(text, label)
    elif re.search(r"^TY  - ", text, re.M):
        records = parse_ris(text, label)
    else:
        raise ValueError(f"{path.name}: unrecognised format. Export as RIS, NBIB, BibTeX or CSV")
    if not records:
        raise ValueError(f"{path.name}: no records found")
    return records
