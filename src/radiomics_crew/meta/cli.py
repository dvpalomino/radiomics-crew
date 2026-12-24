"""Commands of the systematic review pipeline: ``python -m radiomics_crew meta <command> <folder>``."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from ..settings import settings
from .protocol import Protocol, dump_protocol, load_protocol
from .workspace import Workspace, WorkspaceError


def _runner(args):
    from .runner import CrewRunner

    return CrewRunner(verbose=getattr(args, "verbose", False))


def _say(title: str, info: dict) -> None:
    print(f"{title}: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in info.items()))


def cmd_init(args) -> None:
    ws = Workspace(args.folder).create()
    target = ws.path("protocol.yaml")
    if target.exists():
        raise WorkspaceError(f"{target} already exists")
    if args.protocol:
        dump_protocol(load_protocol(Path(args.protocol)), target)
    elif args.question:
        fields = yaml.safe_load((settings.knowledge_dir / "pipeline_fields.yaml").read_text(encoding="utf-8"))
        draft = _runner(args).run(
            "draft_protocol",
            Protocol,
            {
                "question": args.question,
                "notes": args.notes or "none",
                "pipeline_fields": ", ".join(f["name"] for f in fields),
            },
        )
        dump_protocol(draft, target)
    else:
        raise WorkspaceError("Pass --question to draft a protocol, or --protocol FILE to use your own")
    print(
        f"Wrote {target}\nReview it, add the studies you already know to search.seed_studies, then run:\n"
        f"  python -m radiomics_crew meta lock {args.folder}"
    )


def cmd_lock(args) -> None:
    info = Workspace(args.folder).lock()
    print(f"Protocol locked at {info['locked_at']}, sha256 {info['sha256'][:16]}")


def cmd_amend(args) -> None:
    info = Workspace(args.folder).lock(args.reason)
    print(f"{len(info['amendments'])} amendments on record")


def cmd_queries(args) -> None:
    from .sources.queries import build

    p = Workspace(args.folder).protocol(require_lock=False)
    for name in p.search.databases:
        print(f"## {name}\n{build(name, p.search)}\n")


def cmd_search(args) -> None:
    from .search import recall_check, run_search

    ws = Workspace(args.folder)
    for r in run_search(ws, args.database):
        if r["status"] == "failed":
            print(f"{r['database']}: FAILED, {r['error']}")
        else:
            print(
                f"{r['database']}: {r['total']} matches, {r['retrieved']} read, {r['new']} new"
                + (" (TRUNCATED by max_per_database)" if r["truncated"] else "")
            )
    recall = recall_check(ws)
    if recall["known"]:
        print(f"Known studies found: {recall['found']} of {recall['known']}")
        for s in recall["missing"]:
            print(f"  missing: {s}")


def cmd_import(args) -> None:
    from .search import import_file

    for f in args.files:
        row = import_file(Workspace(args.folder), f, args.label)
        print(f"{row['database']}: {row['retrieved']} records, {row['new']} new")


def cmd_screen(args) -> None:
    from .screening import screen_abstracts

    _say("Titles and abstracts", screen_abstracts(Workspace(args.folder), _runner(args)))


def cmd_fulltext(args) -> None:
    from .screening import get_fulltexts, screen_fulltexts

    ws = Workspace(args.folder)
    info = get_fulltexts(ws)
    _say("Full texts", info)
    if info["missing"]:
        print(f"Add the missing PDFs listed in {ws.path('fulltext/missing.csv')} and run this again.")
    if not args.download_only:
        _say("Full-text screening", screen_fulltexts(ws, _runner(args)))


def cmd_snowball(args) -> None:
    from .screening import included
    from .search import run_citations

    ws = Workspace(args.folder)
    studies = included(ws)
    if not studies:
        raise WorkspaceError("Citation chasing starts from included studies, and there are none yet")
    row = run_citations(ws, studies)
    print(
        f"FAILED: {row['error']}"
        if row["status"] == "failed"
        else f"{row['retrieved']} cited or citing works, {row['new']} new. Run screen and fulltext again."
    )


def cmd_extract(args) -> None:
    from .extraction import run_extraction
    from .risk import run_risk

    ws, runner = Workspace(args.folder), _runner(args)
    _say("Extraction", run_extraction(ws, runner))
    _say("Risk of bias", run_risk(ws, runner))


def cmd_synthesize(args) -> None:
    from .extraction import write_review_sheet
    from .report import _headline
    from .synthesis import run_synthesis

    ws = Workspace(args.folder)
    write_review_sheet(ws)
    for o in run_synthesis(ws)["outcomes"]:
        print(f"{o['id']}: {_headline(o)}; certainty {o['certainty']['level']}")


def cmd_conclude(args) -> None:
    from .conclusions import write_conclusions

    out = write_conclusions(Workspace(args.folder), _runner(args))
    print(out["answer"])


def cmd_report(args) -> None:
    from .report import write_report

    info = write_report(Workspace(args.folder))
    print(f"Wrote {info['path']}")
    if info["blocking"]:
        print("Before submission:\n" + "\n".join(f"  - {b}" for b in info["blocking"]))


def cmd_sample(args) -> None:
    from .screening import draw_sample

    ws = Workspace(args.folder)
    _say("Validation sample", draw_sample(ws, args.n))
    print(
        f"Fill the 'decision' column of {ws.path('human/validation_sample.csv')} with include, exclude or unclear."
    )


def cmd_status(args) -> None:
    from .report import flow_counts
    from .screening import BATCH, included

    ws = Workspace(args.folder)
    ws.protocol(require_lock=False)
    c = flow_counts(ws, ws.read_json("results/results.json"))
    done = ws.latest("extraction.jsonl", "record_id")
    left = [r for r in included(ws) if r.record_id not in done]
    print("Protocol: " + ("locked" if ws.lock_info() else "not locked"))
    for key in (
        "identified",
        "duplicates",
        "screened",
        "pending_abstract",
        "sought",
        "not_retrieved",
        "assessed",
        "pending_fulltext",
        "reports",
        "studies_pooled",
    ):
        print(f"  {key.replace('_', ' ')}: {c[key]}")
    calls = 2 * math.ceil(c["pending_abstract"] / BATCH) + 2 * c["pending_fulltext"] + 4 * len(left)
    print(
        f"Model calls pending, before adjudications: about {calls}, of which "
        f"{2 * c['pending_fulltext'] + 4 * len(left)} send a full paper"
    )


def cmd_run(args) -> None:
    """Every stage in order. Safe to repeat: finished work is skipped."""
    from .screening import included

    ws = Workspace(args.folder)
    protocol = ws.protocol()
    if not ws.path("records.jsonl").exists():
        cmd_search(args)
    cmd_screen(args)
    cmd_fulltext(args)
    chased = any(
        r["database"] == "citation chasing" and r["status"] == "ok" for r in ws.rows("search/log.jsonl")
    )
    if protocol.search.citation_chasing and not chased and included(ws):
        cmd_snowball(args)
        cmd_screen(args)
        cmd_fulltext(args)
    if not included(ws):
        raise WorkspaceError("No study was included. Check the criteria and the search before going on.")
    cmd_extract(args)
    cmd_synthesize(args)
    cmd_conclude(args)
    cmd_report(args)


def add_parser(sub) -> None:
    meta = sub.add_parser("meta", help="Systematic review and meta-analysis")
    cmds = meta.add_subparsers(dest="meta_command", required=True)

    def add(name: str, func, text: str):
        c = cmds.add_parser(name, help=text)
        c.add_argument("folder", help="Folder of the review")
        c.add_argument("--verbose", action="store_true", help="Show what the agents are doing")
        c.set_defaults(func=run_command, command_func=func, database=None, download_only=False)
        return c

    c = add("init", cmd_init, "Create a review and draft its protocol")
    c.add_argument("--question")
    c.add_argument("--notes", help="Anything the protocol should take into account")
    c.add_argument("--protocol", help="Start from an existing protocol file")
    add("queries", cmd_queries, "Print the query for each database")
    add("lock", cmd_lock, "Fix the protocol before searching")
    add("amend", cmd_amend, "Record a change to a locked protocol").add_argument("--reason", required=True)
    add("search", cmd_search, "Search the databases").add_argument(
        "--database", action="append", help="Only this one; repeatable"
    )
    c = add("import", cmd_import, "Add exports from Embase, Scopus, Web of Science...")
    c.add_argument("files", nargs="+")
    c.add_argument("--label", help="Name of the source")
    add("screen", cmd_screen, "Screen titles and abstracts")
    add("fulltext", cmd_fulltext, "Get full texts and screen them").add_argument(
        "--download-only", action="store_true"
    )
    add("snowball", cmd_snowball, "Follow citations of the included studies")
    add("extract", cmd_extract, "Extract data and assess risk of bias")
    add("synthesize", cmd_synthesize, "Run the meta-analyses")
    add("conclude", cmd_conclude, "Write the conclusions")
    add("report", cmd_report, "Write the report and its figures")
    add("sample", cmd_sample, "Draw records for a person to screen").add_argument("-n", type=int, default=100)
    add("status", cmd_status, "Progress and pending model calls")
    add("run", cmd_run, "All stages, resuming where it stopped")


def run_command(args) -> None:
    try:
        args.command_func(args)
    except (WorkspaceError, ValidationError, yaml.YAMLError) as exc:
        sys.exit(f"Error: {exc}")
