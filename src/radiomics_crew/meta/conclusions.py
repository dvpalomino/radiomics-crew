"""Written conclusions, with a mechanical guard on their numbers and citations."""

from __future__ import annotations

import json
import re

from .protocol import now
from .runner import Runner
from .schemas import Conclusions, Critique
from .workspace import Workspace, WorkspaceError

SECTIONS = (
    "answer",
    "heterogeneity",
    "limitations_evidence",
    "limitations_review",
    "implications_practice",
    "implications_research",
)


def _round(x):
    if isinstance(x, float):
        return round(x, 3) if abs(x) >= 0.001 or x == 0 else float(f"{x:.1e}")
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    return [_round(v) for v in x] if isinstance(x, list) else x


def digest(ws: Workspace, results: dict) -> dict:
    """The results without per-effect detail: what the writer is allowed to know."""
    outcomes = []
    for o in results["outcomes"]:
        pooled = {
            k: v
            for k, v in (o["pooled"] or {}).items()
            if k not in {"analysis_scale", "mu", "mu_cov", "sigma"}
        }
        contributing = sorted({r["study_id"] for r in o["effects"]})
        outcomes.append(
            {
                **{
                    k: o[k]
                    for k in (
                        "id",
                        "name",
                        "measure",
                        "primary",
                        "null_value",
                        "decision_threshold",
                        "unit_of_analysis",
                        "k_studies",
                    )
                },
                "pooled": pooled or None,
                "why_not_pooled": o.get("why_not_pooled"),
                "unpooled": {k: v for k, v in o["unpooled"].items() if k != "per_study"}
                if not pooled
                else None,
                "studies": contributing or sorted(o["unpooled"]["per_study"]),
                "effects_not_pooled": len(o["not_pooled"]),
                "moderators": o["moderators"],
                "sensitivity_analyses": o["sensitivity_analyses"],
                "small_study": o.get("small_study"),
                "certainty": o["certainty"],
            }
        )
    from .screening import validate_against_human

    human = {name: len(ws.human(name)) for name in ("screening.csv", "extraction.csv", "risk_of_bias.csv")}
    rob = [v["overall"] for v in results["risk_of_bias"].values()]
    return _round(
        {
            "n_studies": results["n_studies"],
            "outcomes": outcomes,
            "risk_of_bias": {k: rob.count(k) for k in ("low", "some concerns", "high")},
            "overlapping_datasets": results["overlapping_datasets"],
            "human_corrections": human,
            "human_validation_of_screening": validate_against_human(ws),
        }
    )


def _collect(x, out: set[float]) -> None:
    if isinstance(x, bool) or x is None:
        return
    if isinstance(x, (int, float)):
        out.add(float(x))
    elif isinstance(x, str):
        out.update(float(m) for m in re.findall(r"\d+(?:\.\d+)?", x))
    else:
        for v in x.values() if isinstance(x, dict) else x:
            _collect(v, out)


def unsupported(text: str, allowed: set[float], studies: set[str]) -> list[str]:
    """Numbers and citations in ``text`` that the results do not contain."""
    bad = [c for c in re.findall(r"S\d{3,}", text) if c not in studies]
    plain = re.sub(r"\[[^\]]*S\d{3,}[^\]]*\]|\bS\d{3,}\b", " ", text)
    plain = re.sub(r"(?<=\d),(?=\d{3}\b)", "", plain)
    for m in re.finditer(r"(?<![\w.])(?<![A-Za-z]-)(\d+(?:\.\d+)?)(%?)(?![\w])", plain):
        value, decimals = float(m.group(1)), len(m.group(1).partition(".")[2])
        # Accept the value rounded to the decimals written, as a proportion or as a percentage
        tolerance = 0.5 * 10**-decimals + 1e-9
        forms = [abs(a) for a in allowed] + [abs(a) * 100 for a in allowed if abs(a) <= 1]
        exact = decimals == 0 and not m.group(2) and value > 1  # a bare integer is a count, not a rounding
        if value == 95 and m.group(2):
            continue
        if not any(abs(value - a) <= (1e-9 if exact else tolerance) for a in forms):
            bad.append(m.group(0))
    return bad


def _strip(text: str, allowed: set[float], studies: set[str]) -> tuple[str, list[str]]:
    kept, removed = [], []
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z\[(])", text.strip()):
        (removed if unsupported(sentence, allowed, studies) else kept).append(sentence)
    return " ".join(kept), removed


def write_conclusions(ws: Workspace, runner: Runner) -> dict:
    p, results = ws.protocol(), ws.read_json("results/results.json")
    if not results:
        raise WorkspaceError(f"Run the synthesis first: meta synthesize {ws.root}")
    facts = digest(ws, results)
    blob = json.dumps(facts, ensure_ascii=False, indent=1)
    allowed: set[float] = set()
    _collect(facts, allowed)
    _collect(p.question, allowed)
    ids = {r["study_id"] for o in results["outcomes"] for r in o["effects"]} | set(results["risk_of_bias"])
    inputs = {"question": p.question, "results": blob, "revision": ""}
    draft = runner.run("write_conclusions", Conclusions, inputs)
    critique = runner.run(
        "critique_conclusions",
        Critique,
        {"question": p.question, "draft": draft.model_dump_json(indent=1), "results": blob},
    )
    wrong = {n for s in _texts(draft) for n in unsupported(s, allowed, ids)}
    if critique.problems or wrong:
        notes = [f'- "{x.statement}": {x.problem} {x.fix}' for x in critique.problems]
        notes += [f"- {n} is not in the results; remove it or use a value that is" for n in sorted(wrong)]
        inputs["revision"] = (
            "This is a revision. Correct these problems and keep the rest:\n"
            + "\n".join(notes)
            + "\n\nPrevious draft:\n"
            + draft.model_dump_json(indent=1)
        )
        draft = runner.run("write_conclusions", Conclusions, inputs)
    removed: list[str] = []
    out: dict = {}
    for name in SECTIONS:
        out[name], gone = _strip(getattr(draft, name), allowed, ids)
        removed += gone
    known = {o["id"] for o in results["outcomes"]}
    out["by_outcome"] = {}
    for item in draft.by_outcome:
        if item.outcome_id in known:
            out["by_outcome"][item.outcome_id], gone = _strip(item.text, allowed, ids)
            removed += gone
    out |= {
        "removed_sentences": removed,
        "critique": [x.model_dump() for x in critique.problems],
        "at": now(),
        "results_at": results["at"],
    }
    ws.write_json("results/conclusions.json", out)
    ws.log("conclusions", "done", removed=len(removed))
    return out


def _texts(c: Conclusions) -> list[str]:
    return [getattr(c, s) for s in SECTIONS] + [i.text for i in c.by_outcome]
