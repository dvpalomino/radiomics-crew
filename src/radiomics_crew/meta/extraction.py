"""Extraction: two independent readings, reconciliation, and a mechanical check of every quotation.

A number enters the meta-analysis only if the passage quoted for it exists in the paper and contains
the number. A language model can misread a table; it cannot get an invented number past a string search.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from .features import identify
from .fulltext import read_text
from .protocol import Protocol, now
from .records import Record
from .runner import Runner
from .schemas import NUMERIC, Characteristic, EffectData, StudyData
from .screening import Failures, _parallel, included
from .workspace import Workspace, WorkspaceError

SAMPLE_SIZES = {"n", "n2", "total", "n_pos", "n_neg", "raters", "ci_level"}


# -- quotation checks ------------------------------------------------------------------------
def normalise(text: str) -> str:
    """Forgive typography (dashes, ligatures, spacing, case) and nothing else."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text).replace("\u00b7", ".")
    text = re.sub(r"[\u2018\u2019\u201c\u201d'\"`|]", "", text)
    return re.sub(r"\s+", "", text).lower()


def quote_found(quote: str, normalised_source: str) -> bool:
    """Every part of the quote must be in the source. '...' may join two passages."""
    parts = [normalise(p) for p in re.split(r"\.\.\.|\u2026|\[\.\.\.\]", quote)]
    parts = [p for p in parts if p]
    return bool(parts) and sum(map(len, parts)) >= 8 and all(p in normalised_source for p in parts)


def _numbers(text: str) -> list[float]:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u2212]", "-", text).replace("\u00b7", ".")
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    # A dash between digits is a range, not a minus sign
    return [float(m) for m in re.findall(r"(?:(?<![\d.\w)])-)?\d*\.?\d+", text)]


def number_in(value: float, text: str) -> bool:
    """The number as printed, as a percentage of it, or with the sign written elsewhere."""
    numbers = _numbers(text)
    targets = (value, value * 100)
    return any(abs(abs(x) - abs(t)) <= 1e-9 + 1e-6 * abs(t) for x in numbers for t in targets)


def check_effect(e: EffectData, normalised_source: str) -> tuple[str, str]:
    """'verified', or why not. Sample sizes may be quoted from another passage."""
    if not e.quote:
        return "no quote", ""
    if not quote_found(e.quote, normalised_source):
        return "quote not found", e.quote[:120]
    if e.n_quote and not quote_found(e.n_quote, normalised_source):
        return "sample size quote not found", e.n_quote[:120]
    both = f"{e.quote} {e.n_quote}"
    missing = [
        k
        for k in NUMERIC
        if (v := getattr(e, k)) is not None
        and not number_in(v, both if k in SAMPLE_SIZES else e.quote)
        and not (k == "ci_level" and v == 95)
        and not (k == "raters" and v == 2)  # "two readers", "test-retest"
    ]
    return ("number not in quote", ", ".join(missing)) if missing else ("verified", "")


# -- reconciliation --------------------------------------------------------------------------
def _main_values(e: EffectData) -> tuple:
    if e.tp is not None:
        return (e.tp, e.fp, e.fn, e.tn)
    if e.value is None and e.events is not None and e.total:
        return (round(e.events / e.total, 3), None)
    return (e.value, e.value2)


def _close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= 0.0051 * max(1.0, abs(a), abs(b)) if abs(a) <= 1 else abs(a - b) <= 0.005 * abs(a)


def _similar(a: EffectData, b: EffectData) -> float:
    ta, tb = (f"{e.condition} {e.feature} {e.split}".lower() for e in (a, b))
    return SequenceMatcher(None, ta, tb, autojunk=False).ratio()


def _conflicts(a: EffectData, b: EffectData) -> list[str]:
    """Numeric fields that both extractors filled in with different values."""
    return [
        k
        for k in NUMERIC
        if (x := getattr(a, k)) is not None and (y := getattr(b, k)) is not None and not _close(x, y)
    ]


def match_effects(a: list[EffectData], b: list[EffectData]):
    """Pair the two extractions. Returns agreed effects and the two lists of disputed ones."""
    pairs = []
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            if x.outcome_id == y.outcome_id and all(map(_close, _main_values(x), _main_values(y))):
                pairs.append((not _conflicts(x, y), _similar(x, y), i, j))
    pairs.sort(key=lambda t: (-t[0], -t[1], t[2], t[3]))
    used_a, used_b, agreed = set(), set(), []
    for clean, _, i, j in pairs:
        if i in used_a or j in used_b or not clean:
            continue
        used_a.add(i)
        used_b.add(j)
        x, y = a[i], b[j]
        # Each extractor may have caught a detail the other left out
        fills = {k: getattr(y, k) for k in NUMERIC if getattr(x, k) is None and getattr(y, k) is not None}
        merged = x.model_copy(update=fills)
        for k in ("condition", "feature", "n_quote", "spearman", "paired"):
            if not getattr(merged, k) and getattr(y, k) is not None:
                setattr(merged, k, getattr(y, k))
        merged.moderators = {**y.moderators, **x.moderators}
        if fills:
            # The quotes must cover the numbers that came from the second reading
            merged.quote = x.quote if y.quote in x.quote else f"{x.quote} ... {y.quote}"
            if y.n_quote and y.n_quote not in merged.n_quote:
                merged.n_quote = f"{merged.n_quote} ... {y.n_quote}".strip(" .")
        agreed.append(merged)
    return (
        agreed,
        [e for i, e in enumerate(a) if i not in used_a],
        [e for j, e in enumerate(b) if j not in used_b],
    )


def _same_value(x: str, y: str) -> bool:
    nx, ny = normalise(x), normalise(y)
    return nx == ny or (min(len(nx), len(ny)) >= 3 and (nx in ny or ny in nx))


def match_characteristics(a: list[Characteristic], b: list[Characteristic]):
    da, db = {c.field: c for c in a if c.value}, {c.field: c for c in b if c.value}
    agreed, disputed_a, disputed_b = [], [], []
    for name in dict.fromkeys([*da, *db]):
        x, y = da.get(name), db.get(name)
        if x and y and _same_value(x.value, y.value):
            agreed.append(x if len(x.value) >= len(y.value) else y)
        else:
            disputed_a += [x] if x else []
            disputed_b += [y] if y else []
    return agreed, disputed_a, disputed_b


def _dump(items) -> str:
    return (
        "\n".join(i.model_dump_json(exclude_none=True, exclude_defaults=True) for i in items) or "(nothing)"
    )


def describe_outcomes(p: Protocol) -> str:
    return "\n".join(
        f"- {o.id} ({o.measure}): {o.name}. {o.definition} Unit: {o.unit_of_analysis}." for o in p.outcomes
    )


def _clean(p: Protocol, data: StudyData) -> StudyData:
    """Drop items outside the protocol, so that a made-up outcome or field cannot enter the review."""
    outcomes, fields = {o.id for o in p.outcomes}, {f.name: f for f in p.all_fields()}
    data.effects = [e for e in data.effects if e.outcome_id in outcomes]
    kept = []
    for c in data.characteristics:
        spec = fields.get(c.field)
        if spec is None or not c.value.strip():
            continue
        if spec.type == "category" and spec.values:
            c.value = next((v for v in spec.values if v.lower() == c.value.strip().lower()), "")
            if not c.value:
                continue
        kept.append(c)
    data.characteristics = kept
    return data


def extract_one(ws: Workspace, runner: Runner, p: Protocol, record: Record) -> dict:
    text, cut = read_text(ws, record.record_id)
    source = normalise(ws.path("fulltext", f"{record.record_id}.txt").read_text(encoding="utf-8"))
    fields = "\n".join(
        f"- {f.name} ({f.type}{': ' + ', '.join(f.values) if f.values else ''}): {f.description}"
        for f in p.all_fields()
    )
    inputs = {"question": p.question, "fields": fields, "outcomes": describe_outcomes(p), "text": text}
    a, b = (
        _clean(p, runner.run("extract_study", StudyData, inputs, agent))
        for agent in ("extractor_methods", "extractor_statistics")
    )
    effects, ea, eb = match_effects(a.effects, b.effects)
    chars, ca, cb = match_characteristics(a.characteristics, b.characteristics)
    origin = ["both extractors"] * len(effects)
    if ea or eb or ca or cb:
        fixed = _clean(
            p,
            runner.run(
                "adjudicate_extraction",
                StudyData,
                {
                    "question": p.question,
                    "outcomes": describe_outcomes(p),
                    "disputed_a": _dump([*ca, *ea]),
                    "disputed_b": _dump([*cb, *eb]),
                    "text": text,
                },
            ),
        )
        effects += fixed.effects
        origin += ["adjudicator"] * len(fixed.effects)
        have = {c.field for c in chars}
        chars += [c for c in fixed.characteristics if c.field not in have]
    out = []
    for e, by in zip(effects, origin, strict=True):
        status, detail = check_effect(e, source)
        out.append({**e.model_dump(), "origin": by, "check": status, "check_detail": detail})
    total = len(a.effects) + len(b.effects)
    return {
        "record_id": record.record_id,
        "characteristics": [
            {**c.model_dump(), "quote_found": quote_found(c.quote, source) if c.quote else False}
            for c in chars
        ],
        "effects": out,
        "missing_outcomes": list(dict.fromkeys(a.missing_outcomes + b.missing_outcomes)),
        "agreement": {
            "effects_a": len(a.effects),
            "effects_b": len(b.effects),
            "matched": origin.count("both extractors"),
            "rate": 2 * origin.count("both extractors") / total if total else None,
        },
        "text_truncated": cut,
        "at": now(),
    }


def run_extraction(ws: Workspace, runner: Runner) -> dict:
    p, done = ws.protocol(), ws.latest("extraction.jsonl", "record_id")
    todo = [r for r in included(ws) if r.record_id not in done]
    fails = Failures(ws, "extraction")
    _parallel(
        todo,
        lambda r: extract_one(ws, runner, p, r),
        lambda row: ws.append("extraction.jsonl", row),
        fails,
        lambda r: r.record_id,
    )
    write_review_sheet(ws)
    return {"extracted": len(todo) - fails.total, "failed": fails.total}


# -- assembled data --------------------------------------------------------------------------
def studies(ws: Workspace) -> list[dict]:
    """Included studies with their data after human corrections.

    Study ids follow the order of the records. Several reports of one study share the id given by the
    first of them once a person links them in human/study_links.csv.
    """
    data = ws.latest("extraction.jsonl", "record_id")
    records = [r for r in included(ws)]
    links = {h["record_id"]: h["same_study_as"] for h in ws.human("study_links.csv") if h["same_study_as"]}
    known = {r.record_id for r in records}
    ids: dict[str, str] = {}

    def root(rid: str, seen: tuple = ()) -> str:
        target = links.get(rid)
        if not target or target not in known or target in seen:
            return rid
        return root(target, (*seen, rid))

    for r in records:
        main = root(r.record_id)
        if main not in ids:
            ids[main] = f"S{int(main[1:]):03d}"
        ids[r.record_id] = ids[main]
    edits: dict[str, list[dict]] = {}
    for h in ws.human("extraction.csv"):
        edits.setdefault(h["effect_id"], []).append(h)
    out = []
    for r in records:
        row = data.get(r.record_id)
        effects = []
        for i, raw in enumerate((row or {}).get("effects", []), 1):
            effect_id = f"{r.record_id}-E{i:02d}"
            e = {**raw, "effect_id": effect_id}
            for h in edits.pop(effect_id, []):
                e = _apply(e, h)
            e["ibsi"] = identify(e.get("feature") or "")
            effects.append(e)
        out.append(
            {
                "study_id": ids[r.record_id],
                "record_id": r.record_id,
                "label": r.cite(),
                "record": r.model_dump(),
                "extracted": row is not None,
                "characteristics": {c["field"]: c["value"] for c in (row or {}).get("characteristics", [])},
                "quotes": {c["field"]: c for c in (row or {}).get("characteristics", [])},
                "effects": effects,
                "missing_outcomes": (row or {}).get("missing_outcomes", []),
                "agreement": (row or {}).get("agreement"),
                "text_truncated": (row or {}).get("text_truncated", False),
            }
        )
    if edits:
        raise WorkspaceError(f"human/extraction.csv refers to unknown effects: {', '.join(sorted(edits))}")
    return out


def _apply(effect: dict, h: dict) -> dict:
    who = h["reviewer"] or "unnamed"
    if h["action"] == "confirm":
        return {**effect, "check": "confirmed by a person", "check_detail": who}
    if h["action"] == "drop":
        return {**effect, "check": "dropped by a person", "check_detail": f"{who}: {h['reason']}"}
    if h["action"] != "set":
        raise WorkspaceError(f"human/extraction.csv: action '{h['action']}' is not confirm, drop or set")
    name = h["field"]
    if name not in EffectData.model_fields:
        raise WorkspaceError(f"human/extraction.csv: unknown field '{name}'")
    value = {**{k: v for k, v in effect.items() if k in EffectData.model_fields}, name: h["value"] or None}
    fixed = EffectData.model_validate(value)
    if name in NUMERIC and h["value"] and getattr(fixed, name) is None:
        raise WorkspaceError(f"human/extraction.csv: '{h['value']}' is not a number for {name}")
    return {**effect, **fixed.model_dump(), "check": "corrected by a person", "check_detail": who}


USABLE = {"verified", "confirmed by a person", "corrected by a person"}


def write_review_sheet(ws: Workspace) -> None:
    """Every extracted effect with its quotation, ready for a person to check against the paper."""
    rows = [
        {
            "effect_id": e["effect_id"],
            "study_id": s["study_id"],
            "study": s["label"],
            "check": e["check"],
            "detail": e["check_detail"],
            "origin": e["origin"],
            **{k: e.get(k) for k in ("outcome_id", "condition", "feature", "split", *NUMERIC)},
            "quote": e["quote"],
            "n_quote": e["n_quote"],
        }
        for s in studies(ws)
        for e in s["effects"]
    ]
    rows.sort(key=lambda r: r["check"] in USABLE)  # problems first
    ws.write_csv(
        "results/extraction_to_check.csv",
        rows,
        ["effect_id", "study_id", "study", "check"] if not rows else None,
    )
