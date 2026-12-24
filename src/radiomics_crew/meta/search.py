"""Search stage: run every database, import exports, deduplicate, measure recall."""

from __future__ import annotations

from .http import SourceError, redact
from .protocol import now
from .records import Record, clean_doi, deduplicate
from .sources.databases import CLIENTS, chase_citations
from .sources.importers import read_export
from .sources.queries import build
from .workspace import Workspace, WorkspaceError


def load_records(ws: Workspace) -> list[Record]:
    return [Record(**r) for r in ws.rows("records.jsonl")]


def _store(ws: Workspace, new: list[Record]) -> dict:
    before = load_records(ws)
    unique, merges = deduplicate(new, before)
    ws.rewrite("records.jsonl", [r.model_dump() for r in unique])
    for m in merges:
        ws.append("search/merges.jsonl", m)
    return {"retrieved": len(new), "new": len(unique) - len(before), "duplicates": len(merges)}


def run_search(ws: Workspace, databases: list[str] | None = None) -> list[dict]:
    protocol = ws.protocol()
    unknown = set(databases or []) - set(CLIENTS)
    if unknown:
        raise WorkspaceError(f"Unknown database(s): {', '.join(sorted(unknown))}")
    log = []
    for name in databases or protocol.search.databases:
        query = build(name, protocol.search)
        row = {"database": name, "query": query, "at": now(), "cap": protocol.search.max_per_database}
        try:
            found, total = CLIENTS[name](query, protocol.search, protocol.search.max_per_database)
        except (SourceError, ValueError, KeyError) as exc:
            # A database that failed must show in the report: a silent gap looks like a complete search
            row |= {"status": "failed", "error": redact(f"{type(exc).__name__}: {exc}")[:500], "total": None}
        else:
            row |= {"status": "ok", "total": total, **_store(ws, found)}
            row["truncated"] = total > len(found)
        ws.append("search/log.jsonl", row)
        log.append(row)
    if all(r["status"] == "failed" for r in log):
        raise WorkspaceError(
            "Every database failed:\n" + "\n".join(f"  {r['database']}: {r['error']}" for r in log)
        )
    return log


def import_file(ws: Workspace, path, label: str | None = None) -> dict:
    """Add an export from Embase, Scopus, Web of Science or any reference manager."""
    from pathlib import Path

    path = Path(path)
    if not path.exists():
        raise WorkspaceError(f"{path} does not exist")
    try:
        records = read_export(path, label)
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    ws.path("search/imports", path.name).write_bytes(path.read_bytes())
    row = {
        "database": label or path.stem,
        "query": f"imported file {path.name}",
        "at": now(),
        "status": "ok",
        "total": len(records),
        **_store(ws, records),
        "truncated": False,
        "import": True,
    }
    ws.append("search/log.jsonl", row)
    return row


def run_citations(ws: Workspace, included: list[Record]) -> dict:
    row = {
        "database": "citation chasing",
        "query": f"references and citations of {len(included)} included studies",
        "at": now(),
    }
    try:
        found, total = chase_citations(included)
    except (SourceError, KeyError, ValueError) as exc:
        row |= {"status": "failed", "error": redact(str(exc))[:500], "total": None}
    else:
        row |= {"status": "ok", "total": total, **_store(ws, found), "truncated": total > len(found)}
    ws.append("search/log.jsonl", row)
    return row


def recall_check(ws: Workspace) -> dict:
    """Share of the known relevant studies that the search found."""
    seeds = ws.protocol(require_lock=False).search.seed_studies
    records = load_records(ws)
    dois, pmids = {r.doi for r in records if r.doi}, {r.pmid for r in records if r.pmid}
    missing = [s for s in seeds if not (clean_doi(s) in dois if clean_doi(s) else s.strip() in pmids)]
    return {"known": len(seeds), "found": len(seeds) - len(missing), "missing": missing}


def latest_log(ws: Workspace) -> list[dict]:
    """The last attempt per source, which is what the report describes."""
    return list(ws.latest("search/log.jsonl", "database", "query").values())
