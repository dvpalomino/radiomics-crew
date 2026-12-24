"""Risk of bias with a published-instrument adaptation, and METRICS as a quality score.

Agents answer signalling questions. The judgement per domain follows from the answers by a fixed rule,
so the same answers always give the same rating, and a person can override any domain.
"""

from __future__ import annotations

import yaml

from ..settings import settings
from .agreement import cohen_kappa
from .extraction import normalise, quote_found
from .fulltext import read_text
from .protocol import Protocol, now
from .records import Record
from .runner import Runner
from .schemas import Answer, RiskAnswers
from .screening import Failures, _parallel, included
from .workspace import Workspace, WorkspaceError

LEVELS = ("low", "some concerns", "high")
_CAUTION = {"N": 4, "PN": 3, "NI": 2, "PY": 1, "Y": 0, "NA": 0}


def load_instrument(name: str) -> dict:
    path = settings.knowledge_dir / "rob" / f"{name}.yaml"
    if not path.exists():
        options = ", ".join(sorted(p.stem for p in path.parent.glob("*.yaml")))
        raise WorkspaceError(f"Unknown risk of bias instrument '{name}'. Available: {options}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_metrics() -> dict:
    return yaml.safe_load((settings.knowledge_dir / "metrics_score.yaml").read_text(encoding="utf-8"))


def judge_domain(questions: list[dict], answers: dict[str, str]) -> str:
    """High if a critical question is answered no. Some concerns if anything else is negative or unknown."""
    level = "low"
    for q in questions:
        a = answers.get(q["id"], "NI")
        if a in {"N", "PN"} and q["critical"]:
            return "high"
        if a in {"N", "PN"} or (a == "NI" and q["critical"]):
            level = "some concerns"
    if level == "low" and sum(answers.get(q["id"], "NI") == "NI" for q in questions) > len(questions) / 2:
        level = "some concerns"
    return level


def metrics_score(answers: dict[int, str]) -> dict:
    """Weighted percentage over the applicable items (Kocak et al. 2024)."""
    spec = load_metrics()
    achieved = possible = 0.0
    for item in spec["items"]:
        a = answers.get(item["id"], "no")
        if a == "not applicable" and item.get("only_if"):
            continue  # only conditional items can be waived
        possible += item["weight"]
        achieved += item["weight"] if a == "yes" else 0
    score = 100 * achieved / possible
    bands = ((20, "very low"), (40, "low"), (60, "moderate"), (80, "good"), (101, "excellent"))
    return {"score": round(score, 1), "category": next(name for top, name in bands if score < top)}


def _metrics_prompt() -> str:
    spec = load_metrics()
    lines = [
        f"  {i['id']}. {i['text']}"
        + (f" [only if: {spec['conditions'][i['only_if']]}]" if i.get("only_if") else "")
        for i in spec["items"]
    ]
    return (
        "\nAlso score METRICS. In metrics, return for each item number whether the paper meets it: yes, no, or "
        "not applicable (only for items marked [only if]).\n" + "\n".join(lines)
    )


def assess_one(ws: Workspace, runner: Runner, p: Protocol, record: Record) -> dict:
    tool = load_instrument(p.rob_instrument)
    questions = {q["id"]: q for d in tool["domains"] for q in d["questions"]}
    text, _ = read_text(ws, record.record_id)
    source = normalise(ws.path("fulltext", f"{record.record_id}.txt").read_text(encoding="utf-8"))
    listing = "\n".join(
        f"{d['id']} {d['name']}\n" + "\n".join(f"  {q['id']} {q['text']}" for q in d["questions"])
        for d in tool["domains"]
    )
    # METRICS scores studies that build models; it does not apply to reliability or meta-research
    use_metrics = p.quality_score and p.review_type in {"accuracy", "prediction", "association", "comparison"}
    inputs = {
        "instrument": tool["name"],
        "question": p.question,
        "questions": listing,
        "text": text,
        "metrics": _metrics_prompt() if use_metrics else "Leave metrics empty.",
    }
    replies = [
        runner.run("assess_risk", RiskAnswers, inputs, a) for a in ("risk_assessor_a", "risk_assessor_b")
    ]
    a, b = (
        {x.question_id.strip(): x for x in r.answers if x.question_id.strip() in questions} for r in replies
    )
    blank = {q: Answer(question_id=q, answer="NI", reason="not answered") for q in questions}
    a, b = {**blank, **a}, {**blank, **b}

    def side(x: Answer) -> str:
        return "positive" if x.answer in {"Y", "PY", "NA"} else "unknown" if x.answer == "NI" else "negative"

    disputed = [q for q in questions if side(a[q]) != side(b[q])]
    final = {q: max((a[q], b[q]), key=lambda x: _CAUTION[x.answer]) for q in questions if q not in disputed}
    if disputed:
        listing = "\n".join(
            f"{q} {questions[q]['text']}\n  first: {a[q].answer}, {a[q].reason}\n  second: {b[q].answer}, {b[q].reason}"
            for q in disputed
        )
        reply = runner.run("adjudicate_risk", RiskAnswers, {"disputed": listing, "text": text})
        settled = {x.question_id.strip(): x for x in reply.answers}
        for q in disputed:  # unsettled: keep the more cautious of the two
            final[q] = settled.get(q) or max((a[q], b[q]), key=lambda x: _CAUTION[x.answer])
    values = {q: x.answer for q, x in final.items()}
    row = {
        "record_id": record.record_id,
        "instrument": p.rob_instrument,
        "answers": [
            {
                **final[q].model_dump(),
                "question_id": q,
                "a": a[q].answer,
                "b": b[q].answer,
                "quote_found": quote_found(final[q].quote, source) if final[q].quote else None,
            }
            for q in questions
        ],
        "domains": {d["id"]: judge_domain(d["questions"], values) for d in tool["domains"]},
        "at": now(),
    }
    if use_metrics:
        ma, mb = ({m.item: m.met for m in r.metrics} for r in replies)
        if ma and mb:
            # An item counts as met only if both assessors found it
            both = {
                i: "yes"
                if ma.get(i) == mb.get(i) == "yes"
                else "not applicable"
                if "not applicable" in (ma.get(i), mb.get(i)) and ma.get(i) == mb.get(i)
                else "no"
                for i in range(1, 31)
            }
            row["metrics"] = {
                **metrics_score(both),
                "a": metrics_score(ma)["score"],
                "b": metrics_score(mb)["score"],
            }
    return row


def run_risk(ws: Workspace, runner: Runner) -> dict:
    p, done = ws.protocol(), ws.latest("risk_of_bias.jsonl", "record_id")
    load_instrument(p.rob_instrument)
    todo = [r for r in included(ws) if r.record_id not in done]
    fails = Failures(ws, "risk of bias")
    _parallel(
        todo,
        lambda r: assess_one(ws, runner, p, r),
        lambda row: ws.append("risk_of_bias.jsonl", row),
        fails,
        lambda r: r.record_id,
    )
    return {"assessed": len(todo) - fails.total, "failed": fails.total}


def judgements(ws: Workspace, studies: list[dict]) -> dict[str, dict]:
    """Domain and overall ratings per study, after human overrides. Overall is the worst domain."""
    rows = ws.latest("risk_of_bias.jsonl", "record_id")
    out: dict[str, dict] = {}
    for s in studies:
        row = rows.get(s["record_id"])
        if row and s["study_id"] not in out:
            out[s["study_id"]] = {"domains": dict(row["domains"]), "human": [], "metrics": row.get("metrics")}
    for h in ws.human("risk_of_bias.csv"):
        if h["judgement"] not in LEVELS:
            raise WorkspaceError(
                f"human/risk_of_bias.csv: '{h['judgement']}' is not one of {', '.join(LEVELS)}"
            )
        entry = out.setdefault(h["study_id"], {"domains": {}, "human": [], "metrics": None})
        entry["domains"][h["domain"]] = h["judgement"]
        entry["human"].append(h["domain"])
    for entry in out.values():
        entry["overall"] = max(entry["domains"].values(), key=LEVELS.index)
    return out


def risk_agreement(ws: Workspace) -> dict:
    rows = ws.latest("risk_of_bias.jsonl", "record_id").values()
    pairs = [
        (x["a"], x["b"]) for r in rows for x in r["answers"] if x["a"] and x["b"]
    ]  # single readings left out
    a, b = (
        [v in {"Y", "PY", "NA"} for v in side] for side in (zip(*pairs, strict=True) if pairs else ([], []))
    )
    return cohen_kappa(a, b)
