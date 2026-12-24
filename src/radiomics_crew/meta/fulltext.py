"""Obtain and read full texts: Europe PMC XML, open-access PDFs, and PDFs the user drops in.

Tables matter more than prose here, since that is where the numbers are. JATS tables are written as
pipe-separated rows so that a value stays next to its row and column labels.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from ..settings import settings
from .http import SourceError, get
from .records import Record
from .workspace import Workspace

EPMC_XML = "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
_SKIP = {"ref-list", "table-wrap", "fig", "tex-math", "alternatives"}


def _flat(node: ET.Element) -> str:
    return " ".join("".join(node.itertext()).split())


def _prose(node: ET.Element) -> str:
    """Text of a paragraph without the tables, figures and TeX nested in it."""
    out = [node.text or ""]
    for child in node:
        if child.tag not in _SKIP:
            out.append(_prose(child))
        elif child.tag == "alternatives":
            out.append(" ".join(_flat(c) for c in child if c.tag not in {"tex-math", "graphic"}))
        out.append(child.tail or "")
    return "".join(out)


def _table(wrap: ET.Element) -> str:
    title = " ".join(_flat(n) for tag in ("label", "caption") for n in wrap.findall(tag))
    lines = [f"[TABLE] {title}"]
    carry: dict[int, tuple[int, str]] = {}  # column -> (rows left, text) for cells that span rows
    for tr in wrap.iter("tr"):
        row, col = [], 0
        for cell in [c for c in tr if c.tag in {"td", "th"}]:
            while col in carry:
                left, text = carry.pop(col)
                row.append(text)
                if left > 1:
                    carry[col] = (left - 1, text)
                col += 1
            text = _flat(cell)
            colspan = int(cell.get("colspan") or 1) if (cell.get("colspan") or "1").isdigit() else 1
            rowspan = int(cell.get("rowspan") or 1) if (cell.get("rowspan") or "1").isdigit() else 1
            for _ in range(min(colspan, 30)):
                row.append(text)
                if rowspan > 1:
                    carry[col] = (rowspan - 1, text)
                col += 1
        while col in carry:
            left, text = carry.pop(col)
            row.append(text)
            if left > 1:
                carry[col] = (left - 1, text)
            col += 1
        if any(row):
            lines.append(" | ".join(row))
    foot = " ".join(_flat(n) for n in wrap.findall("table-wrap-foot"))
    return "\n".join(lines + ([f"Note: {foot}"] if foot else []))


def jats_to_text(xml: str) -> str:
    root = ET.fromstring(xml)
    out: list[str] = []
    title = root.find(".//article-meta//article-title")
    if title is not None:
        out.append(f"# {_flat(title)}")
    for abstract in root.findall(".//article-meta/abstract"):
        out.append("## Abstract\n" + _flat(abstract))

    def walk(node: ET.Element, depth: int) -> None:
        for child in node:
            if child.tag == "sec":
                heading = child.find("title")
                if heading is not None:
                    out.append(f"{'#' * min(depth, 5)} {_flat(heading)}")
                walk(child, depth + 1)
            elif child.tag in {"p", "list", "disp-quote", "boxed-text", "statement"}:
                text = " ".join(_prose(child).split())
                if text:
                    out.append(text)
                out.extend(_table(t) for t in child.iter("table-wrap"))
            elif child.tag == "table-wrap":
                out.append(_table(child))
            elif child.tag == "table-wrap-group":
                out.extend(_table(t) for t in child.iter("table-wrap"))
            elif child.tag == "fig":
                out.append(
                    f"[FIGURE] {' '.join(_flat(n) for t in ('label', 'caption') for n in child.findall(t))}"
                )

    for part in ("body", "floats-group"):
        node = root.find(f".//{part}")
        if node is not None:
            walk(node, 2)
    return "\n\n".join(out)


def pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
    except (PyPdfError, ValueError, KeyError, OSError) as exc:
        raise SourceError(f"unreadable PDF ({type(exc).__name__})") from exc
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)  # rejoin words broken at the line end
    if len(text.split()) < 300:
        raise SourceError("the PDF has almost no text, so it is probably a scan and needs OCR")
    return text


def local_file(ws: Workspace, record: Record) -> Path | None:
    """A file the user supplied, named by record id, PMID or DOI (with '/' written as '_')."""
    names = {record.record_id.lower(), record.pmid, record.pmcid.lower(), record.doi.replace("/", "_")} - {""}
    for path in sorted(ws.path("fulltext", "pdf").glob("*")):
        if path.stem.lower() in names and path.suffix.lower() in {".pdf", ".txt", ".md", ".xml"}:
            return path
    return None


def _read_local(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        return pdf_to_text(path.read_bytes())
    text = path.read_text(encoding="utf-8", errors="replace")
    return jats_to_text(text) if path.suffix.lower() == ".xml" else text


def _unpaywall(doi: str) -> list[str]:
    if not doi or not settings.unpaywall_email:
        return []
    data = get(f"https://api.unpaywall.org/v2/{doi}", {"email": settings.unpaywall_email}).json()
    return [loc["url_for_pdf"] for loc in data.get("oa_locations") or [] if loc.get("url_for_pdf")]


def retrieve(ws: Workspace, record: Record) -> dict:
    """Find the text of one record, best source first. Returns a status row; never raises for one paper."""
    row = {"record_id": record.record_id, "status": "not retrieved", "source": "", "detail": ""}
    target = ws.path("fulltext", f"{record.record_id}.txt")
    problems: list[str] = []

    def done(text: str, source: str) -> dict:
        target.write_text(text, encoding="utf-8")
        return {**row, "status": "retrieved", "source": source, "chars": len(text)}

    if path := local_file(ws, record):
        try:
            return done(_read_local(path), f"supplied file {path.name}")
        except (SourceError, ET.ParseError) as exc:
            problems.append(f"{path.name}: {exc}")
    if record.pmcid:
        try:
            text = jats_to_text(get(EPMC_XML.format(pmcid=record.pmcid)).text)
            if len(text.split()) > 800:
                return done(text, "Europe PMC XML")
            problems.append("Europe PMC holds only the abstract")
        except (SourceError, ET.ParseError) as exc:
            problems.append(f"Europe PMC: {exc}")
    urls = list(record.pdf_urls)
    if record.arxiv:
        urls.insert(0, f"https://arxiv.org/pdf/{record.arxiv}")
    try:
        urls += _unpaywall(record.doi)
    except SourceError as exc:
        problems.append(f"Unpaywall: {exc}")
    for url in list(dict.fromkeys(urls))[:5]:
        if not url.startswith("https://"):
            url = url.replace("http://", "https://", 1)
        try:
            data = get(url, tries=2).content
            if not data[:1024].lstrip().startswith(b"%PDF"):
                raise SourceError("the link does not return a PDF")
            return done(pdf_to_text(data), url)
        except SourceError as exc:
            problems.append(f"{url.split('/')[2]}: {exc}")
    row["detail"] = "; ".join(problems)[:500] or "no open-access copy found"
    return row


def read_text(ws: Workspace, record_id: str, limit: int | None = None) -> tuple[str, bool]:
    """Stored text and whether it was cut. References go first, then the tail."""
    path = ws.path("fulltext", f"{record_id}.txt")
    if not path.exists():
        return "", False
    text = path.read_text(encoding="utf-8")
    limit = limit or settings.max_fulltext_chars
    if len(text) <= limit:
        return text, False
    pattern = r"^\W*(\d+\.?\s*)?(references|bibliography)\W*$"
    headings = list(re.finditer(pattern, text, re.I | re.M))
    m = headings[-1] if headings else None
    if m and m.start() > len(text) * 0.4:
        rest = re.search(r"\n\W*(appendix|supplementary|\[TABLE\])", text[m.end() :], re.I)
        text = text[: m.start()] + (text[m.end() + rest.start() :] if rest else "")
    return text[:limit], len(text) > limit
