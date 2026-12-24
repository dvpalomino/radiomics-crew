"""Screening: two independent votes per record, an adjudicator for conflicts, and human override."""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor

from ..settings import settings
from .agreement import cohen_kappa, share
from .fulltext import read_text, retrieve
from .protocol import Protocol, now
from .records import Record
from .runner import Runner
from .schemas import Decision, Decisions
from .search import load_records
from .workspace import Workspace, WorkspaceError

BATCH = 10
REVIEWERS = ("screener_inclusive", "screener_strict")
NOT_PRIMARY = {"retraction of publication", "retraction notice", "published erratum", "erratum"}


class Failures:
    """Tolerate a paper that breaks a call; stop when everything breaks, for instance on a bad API key."""

    def __init__(self, ws: Workspace, stage: str, limit: int = 5):
        self.ws, self.stage, self.limit, self.streak, self.total = ws, stage, limit, 0, 0

    def ok(self) -> None:
        self.streak = 0

    def record(self, item: str, exc: Exception) -> None:
        self.streak += 1
        self.total += 1
        self.ws.log(self.stage, "error", item=item, error=f"{type(exc).__name__}: {str(exc)[:400]}")
        if self.streak >= self.limit:
            raise WorkspaceError(
                f"{self.streak} calls in a row failed during {self.stage}; stopping. Finished work is saved, so the "
                f"same command resumes. Last error: {type(exc).__name__}: {str(exc)[:300]}"
            ) from exc


def criteria(items) -> str:
    return "\n".join(f"- {c.id}: {c.text}" for c in items) or "- none"


def _base(p: Protocol) -> dict[str, str]:
    return {"question": p.question, "include": criteria(p.include), "exclude": criteria(p.exclude)}


def _card(r: Record) -> str:
    kind = ", ".join(r.pub_types) or "not stated"
    abstract = r.abstract or "(no abstract)"
    return f"record_id: {r.record_id}\ntitle: {r.title}\nyear: {r.year}\ntype: {kind}\nabstract: {abstract}"


def _vote(runner: Runner, p: Protocol, batch: list[Record], agent: str) -> dict[str, Decision]:
    """One reviewer over one batch. Records the model skipped or invented are asked again one by one."""
    ids = {r.record_id for r in batch}
    reply = runner.run(
        "screen_records", Decisions, {**_base(p), "records": "\n\n".join(map(_card, batch))}, agent
    )
    votes = {d.record_id.strip(): d for d in reply.decisions if d.record_id.strip() in ids}
    for r in batch:
        if r.record_id not in votes:
            single = runner.run("screen_records", Decisions, {**_base(p), "records": _card(r)}, agent)
            match = next((d for d in single.decisions if d.record_id.strip() in {r.record_id, ""}), None)
            votes[r.record_id] = match or Decision(
                record_id=r.record_id, decision="unclear", reason="the reviewer gave no answer"
            )
    return votes


def _row(record_id: str, stage: str, a: Decision, b: Decision, final: Decision, by: str) -> dict:
    return {
        "record_id": record_id,
        "stage": stage,
        "vote_a": a.model_dump(),
        "vote_b": b.model_dump(),
        "decision": final.decision,
        "criterion": final.criterion,
        "reason": final.reason,
        "by": by,
        "at": now(),
    }


def _settle(
    runner: Runner, p: Protocol, record_id: str, stage: str, a: Decision, b: Decision, text: str
) -> dict:
    if a.decision == b.decision:
        return _row(record_id, stage, a, b, a, "agreement")
    if stage == "abstract" and "exclude" not in (a.decision, b.decision):
        # include against unclear: both send the record to full text, so there is nothing to settle
        return _row(record_id, stage, a, b, a if a.decision == "include" else b, "agreement")
    reply = runner.run(
        "adjudicate_screening",
        Decisions,
        {
            **_base(p),
            "stage": "title and abstract" if stage == "abstract" else "full text",
            "records": text,
            "vote_a": f"{a.decision} {a.criterion} {a.reason}",
            "vote_b": f"{b.decision} {b.criterion} {b.reason}",
        },
    )
    if not reply.decisions:
        raise ValueError("the adjudicator gave no decision")
    return _row(record_id, stage, a, b, reply.decisions[0], "adjudicator")


def screen_abstracts(ws: Workspace, runner: Runner) -> dict:
    p, records = ws.protocol(), load_records(ws)
    done = ws.latest("screening.jsonl", "record_id", "stage")
    todo = [r for r in records if (r.record_id, "abstract") not in done]
    pending = []
    for r in todo:
        kinds = {t.lower() for t in r.pub_types}
        if r.retracted or kinds & NOT_PRIMARY:
            why = "retracted publication" if r.retracted else "retraction or erratum notice"
            d = Decision(record_id=r.record_id, decision="exclude", criterion="AUTO", reason=why)
            ws.append("screening.jsonl", _row(r.record_id, "abstract", d, d, d, "rule"))
        else:
            pending.append(r)
    batches = [pending[i : i + BATCH] for i in range(0, len(pending), BATCH)]
    fails = Failures(ws, "abstract screening")

    def work(batch: list[Record]) -> list[dict]:
        a, b = (_vote(runner, p, batch, agent) for agent in REVIEWERS)
        return [
            _settle(runner, p, r.record_id, "abstract", a[r.record_id], b[r.record_id], _card(r))
            for r in batch
        ]

    _parallel(
        batches,
        work,
        lambda rows: [ws.append("screening.jsonl", row) for row in rows],
        fails,
        lambda batch: batch[0].record_id,
    )
    return {
        "screened": len(todo) - fails.total * BATCH if fails.total else len(todo),
        "failed_batches": fails.total,
    }


def _parallel(items, work, save, fails: Failures, label) -> None:
    """Bounded parallelism that submits in small waves, so a systematic failure stops early."""
    size = settings.workers
    with ThreadPoolExecutor(size) as pool:
        for i in range(0, len(items), size):
            wave = items[i : i + size]
            for item, future in [(item, pool.submit(work, item)) for item in wave]:
                try:
                    result = future.result()
                except WorkspaceError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad item must not lose the rest of the run
                    fails.record(label(item), exc)
                else:
                    fails.ok()
                    save(result)


def decisions(ws: Workspace, stage: str) -> dict[str, dict]:
    """Final decision per record at a stage. A person's decision replaces the agents'."""
    out = {
        rid: row for (rid, s), row in ws.latest("screening.jsonl", "record_id", "stage").items() if s == stage
    }
    for h in ws.human("screening.csv"):
        if h["stage"] != stage or not h["decision"]:
            continue
        if h["decision"] not in {"include", "exclude", "unclear"}:
            raise WorkspaceError(
                f"human/screening.csv: decision '{h['decision']}' is not include, exclude or unclear"
            )
        out[h["record_id"]] = {
            **out.get(h["record_id"], {}),
            "record_id": h["record_id"],
            "stage": stage,
            "decision": h["decision"],
            "criterion": h["criterion"],
            "reason": h["reason"],
            "by": f"human: {h['reviewer'] or 'unnamed'}",
        }
    return out


def passed_abstract(ws: Workspace) -> list[Record]:
    d = decisions(ws, "abstract")
    return [r for r in load_records(ws) if d.get(r.record_id, {}).get("decision") in {"include", "unclear"}]


def get_fulltexts(ws: Workspace, retry: bool = False) -> dict:
    """Download what is open. Run again after adding PDFs by hand: missing texts are always retried."""
    status = ws.latest("fulltext/status.jsonl", "record_id")
    todo = [
        r for r in passed_abstract(ws) if status.get(r.record_id, {}).get("status") != "retrieved" or retry
    ]
    with ThreadPoolExecutor(settings.workers) as pool:
        for row in pool.map(lambda r: retrieve(ws, r), todo):
            ws.append("fulltext/status.jsonl", row)
    return {"sought": len(passed_abstract(ws)), "missing": write_missing(ws)}


def write_missing(ws: Workspace) -> int:
    """List the full texts still to be found. A text that was already assessed is not missing."""
    assessed = decisions(ws, "fulltext")
    status = ws.latest("fulltext/status.jsonl", "record_id")
    missing = [
        r
        for r in passed_abstract(ws)
        if status.get(r.record_id, {}).get("status") != "retrieved" and r.record_id not in assessed
    ]
    ws.write_csv(
        "fulltext/missing.csv",
        [
            {
                "record_id": r.record_id,
                "file_to_add": f"fulltext/pdf/{r.record_id}.pdf",
                "title": r.title,
                "doi": r.doi,
                "pmid": r.pmid,
                "why": status.get(r.record_id, {}).get("detail", ""),
            }
            for r in missing
        ],
        ["record_id", "file_to_add", "title", "doi", "pmid", "why"],
    )
    return len(missing)


def screen_fulltexts(ws: Workspace, runner: Runner) -> dict:
    p = ws.protocol()
    done = ws.latest("screening.jsonl", "record_id", "stage")
    status = ws.latest("fulltext/status.jsonl", "record_id")
    todo = [
        r
        for r in passed_abstract(ws)
        if status.get(r.record_id, {}).get("status") == "retrieved" and (r.record_id, "fulltext") not in done
    ]
    outcomes = "\n".join(f"- {o.id}: {o.name}. {o.definition}" for o in p.outcomes)
    fails = Failures(ws, "full-text screening")

    def work(r: Record) -> dict:
        text, _ = read_text(ws, r.record_id)
        inputs = {**_base(p), "outcomes": outcomes, "record_id": r.record_id, "text": text}
        votes = []
        for agent in REVIEWERS:
            reply = runner.run("screen_fulltext", Decisions, inputs, agent)
            if not reply.decisions:
                raise ValueError("no decision returned")
            votes.append(reply.decisions[0])
        return _settle(runner, p, r.record_id, "fulltext", *votes, text)

    _parallel(todo, work, lambda row: ws.append("screening.jsonl", row), fails, lambda r: r.record_id)
    return {"assessed": len(todo) - fails.total, "failed": fails.total}


def included(ws: Workspace) -> list[Record]:
    d = decisions(ws, "fulltext")
    return [r for r in load_records(ws) if d.get(r.record_id, {}).get("decision") == "include"]


def screening_agreement(ws: Workspace) -> dict:
    """Agreement between the two agents, before adjudication. Records with one reader do not count."""
    out = {}
    for stage in ("abstract", "fulltext"):
        rows = [
            r
            for (_, s), r in ws.latest("screening.jsonl", "record_id", "stage").items()
            if s == stage and r.get("by") in {"agreement", "adjudicator"} and r.get("vote_b")
        ]
        keep = [[r[k]["decision"] != "exclude" for r in rows] for k in ("vote_a", "vote_b")]
        out[stage] = cohen_kappa(*keep)
    return out


def draw_sample(ws: Workspace, n: int, seed: int = 1) -> dict:
    """Blank sheet for a person to screen, without the agents' answers.

    Half of the sample comes from the records the agents excluded. Errors there are the ones that lose
    studies, and a simple random sample would hold too few relevant records to find them.
    """
    d = {k: v for k, v in ws.latest("screening.jsonl", "record_id", "stage").items() if k[1] == "abstract"}
    records = {r.record_id: r for r in load_records(ws)}
    kept = [rid for (rid, _), v in d.items() if v["decision"] != "exclude"]
    dropped = [rid for (rid, _), v in d.items() if v["decision"] == "exclude" and v["by"] != "rule"]
    if not kept and not dropped:
        raise WorkspaceError("Nothing has been screened yet")
    rng = random.Random(seed)
    half = n // 2
    take_kept = rng.sample(kept, min(n - min(half, len(dropped)), len(kept)))
    take_dropped = rng.sample(dropped, min(n - len(take_kept), len(dropped)))
    chosen = take_kept + take_dropped
    rng.shuffle(chosen)
    rows = [
        {
            "record_id": i,
            "title": records[i].title,
            "abstract": records[i].abstract,
            "doi": records[i].doi,
            "decision": "",
            "reason": "",
        }
        for i in chosen
    ]
    ws.write_csv(
        "human/validation_sample.csv", rows, ["record_id", "title", "abstract", "doi", "decision", "reason"]
    )
    ws.write_json(
        "human/validation_design.json",
        {
            "kept_total": len(kept),
            "dropped_total": len(dropped),
            "kept_sampled": len(take_kept),
            "dropped_sampled": len(take_dropped),
            "seed": seed,
        },
    )
    return {"sampled": len(rows), "kept": len(take_kept), "dropped": len(take_dropped)}


def validate_against_human(ws: Workspace) -> dict | None:
    """Compare the agents with a person on the sample. Sensitivity is weighted back to the full set."""
    import csv

    path, design = ws.path("human/validation_sample.csv"), ws.read_json("human/validation_design.json")
    if not path.exists() or not design:
        return None
    with path.open(newline="", encoding="utf-8-sig") as fh:
        first = fh.readline()
        fh.seek(0)
        rows = list(csv.DictReader(fh, delimiter=";" if first.count(";") > first.count(",") else ","))
    votes = ws.latest("screening.jsonl", "record_id", "stage")
    pairs = []
    for r in rows:
        word = (r.get("decision") or "").strip().lower()
        if word in {"include", "exclude", "unclear"} and (r["record_id"], "abstract") in votes:
            pairs.append((votes[(r["record_id"], "abstract")]["decision"] != "exclude", word != "exclude"))
    if not pairs:
        return None
    kept, dropped = [h for a, h in pairs if a], [h for a, h in pairs if not a]
    caught = sum(kept) / len(kept) * design["kept_total"] if kept else 0.0
    lost = sum(dropped) / len(dropped) * design["dropped_total"] if dropped else 0.0
    return {
        **cohen_kappa([a for a, _ in pairs], [h for _, h in pairs]),
        "wrongly_excluded": share(sum(dropped), len(dropped)),
        "wrongly_kept": share(len(kept) - sum(kept), len(kept)),
        "estimated_sensitivity": caught / (caught + lost) if caught + lost else None,
    }
