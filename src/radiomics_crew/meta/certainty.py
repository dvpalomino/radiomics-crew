"""Certainty of the evidence, following the GRADE domains.

The rules are explicit so that a reader can disagree with one of them. Indirectness needs knowledge of
the setting where the answer will be used, so the program does not rate it: a person does, in
human/certainty.csv, and until then the report says that it is unrated.
"""

from __future__ import annotations

from .protocol import Outcome
from .workspace import WorkspaceError

LEVELS = ("very low", "low", "moderate", "high")
DOMAINS = ("risk of bias", "inconsistency", "indirectness", "imprecision", "publication bias")


def _between(x: float | None, interval) -> bool:
    return x is not None and interval is not None and interval[0] < x < interval[1]


def _weights(o: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in o["effects"]:
        out[r["study_id"]] = out.get(r["study_id"], 0.0) + r.get("weight", 0.0)
    total = sum(out.values())
    # Without pooling weights every study counts the same
    return {k: v / total if total else 1 / len(out) for k, v in out.items()}


def _risk(o: dict, rob: dict) -> tuple[int, str]:
    weights = _weights(o) or {k: 1 / len(o["unpooled"]["per_study"]) for k in o["unpooled"]["per_study"]}
    if not weights:
        return 0, "no study contributes data"
    unrated = [k for k in weights if k not in rob]
    if unrated:
        return 1, f"{len(unrated)} contributing studies have no risk of bias assessment"
    share = {
        lv: 100 * sum(w for k, w in weights.items() if rob[k]["overall"] == lv) for lv in ("low", "high")
    }
    text = (
        f"{share['high']:.0f}% of the weight from studies at high risk and {share['low']:.0f}% from low risk"
    )
    if share["high"] >= 75 and share["low"] < 10:
        return 2, text
    return (1, text) if share["high"] >= 30 or share["low"] < 25 else (0, text)


def _inconsistency(o: dict, spec: Outcome, reference: float | None) -> tuple[int, str]:
    f = o["pooled"]
    if f is None:
        spread = o["unpooled"].get("direction")
        if spread and spread["favour_first"] and spread["favour_second"]:
            return 1, "studies point in opposite directions"
        return 0, "not pooled; no conflicting direction found"
    if spec.measure == "sens_spec":
        worst = max(f["tau_sensitivity"], f["tau_specificity"])
        return (1 if worst > 0.8 else 0), f"largest between-study SD on the logit scale {worst:.2f}"
    text = f"I2 {f['i2']:.0f}%"
    if f["pi"] is None:
        return (1 if f["i2"] >= 75 else 0), text
    text += f", prediction interval {f['pi'][0]:.2f} to {f['pi'][1]:.2f}"
    if reference is not None:
        if _between(reference, f["pi"]) and not _between(reference, f["ci"]):
            return 1, text + f": a new setting could fall on either side of {reference:g}"
        if f["i2"] >= 75 and _between(reference, f["pi"]):
            return 1, text
        return 0, text
    return (1 if f["i2"] >= 75 else 0), text


def _imprecision(o: dict, spec: Outcome, reference: float | None) -> tuple[int, str]:
    f, k = o["pooled"], o["k_studies"]
    if f is None:
        n = len(o["unpooled"]["per_study"])
        return (2 if n < 3 else 1), f"no pooled estimate; {n} studies report the outcome"
    if spec.measure == "sens_spec":
        width = max(
            f["sensitivity_ci"][1] - f["sensitivity_ci"][0], f["specificity_ci"][1] - f["specificity_ci"][0]
        )
        return (1 if width > 0.2 else 0) + (1 if k < 5 else 0), f"{k} studies, widest interval {width:.2f}"
    down, why = 0, [f"{k} studies"]
    if _between(reference, f["ci"]):
        down += 1
        why.append(f"the confidence interval includes {reference:g}")
    elif reference is None and spec.measure in {"icc", "ccc", "correlation", "proportion", "auc"}:
        width = f["ci"][1] - f["ci"][0]
        why.append(f"interval width {width:.2f}")
        down += width > 0.2
    if k < 5:
        down += 1
        why.append("fewer than five studies")
    if f["df"] is not None and f["df"] < 4 and k >= 5:
        down += 1
        why.append("fewer than four effective degrees of freedom")
    return min(down, 2), "; ".join(why)


def _publication(o: dict) -> tuple[int, str]:
    t = o.get("small_study")
    if not t or t.get("p") is None:
        return 0, "too few studies to test for it, so it cannot be ruled out"
    if t["p"] < 0.10:
        return 1, f"small-study effects, p = {t['p']:.3f}"
    return 0, f"no sign of small-study effects, p = {t['p']:.2f}"


def rate(o: dict, spec: Outcome, rob: dict, human: list[dict]) -> dict:
    reference = spec.decision_threshold if spec.decision_threshold is not None else spec.null_value
    found = {
        "risk of bias": _risk(o, rob),
        "inconsistency": _inconsistency(o, spec, reference),
        "indirectness": (0, "not rated: needs a person"),
        "imprecision": _imprecision(o, spec, reference),
        "publication bias": _publication(o),
    }
    domains = {k: {"downgrade": v[0], "reason": v[1], "by": "rule"} for k, v in found.items()}
    for h in human:
        if h["outcome_id"] != spec.id:
            continue
        if h["domain"] not in DOMAINS or h["downgrade"] not in {"0", "1", "2"}:
            raise WorkspaceError(
                f"human/certainty.csv: domain must be one of {', '.join(DOMAINS)} and downgrade 0, 1 or 2"
            )
        domains[h["domain"]] = {
            "downgrade": int(h["downgrade"]),
            "reason": h["reason"],
            "by": h["reviewer"] or "a person",
        }
    total = sum(d["downgrade"] for d in domains.values())
    no_data = not o["effects"] and not o["unpooled"]["per_study"]
    level = "no evidence" if no_data else LEVELS[max(0, 3 - total)]
    return {"level": level, "domains": domains, "provisional": domains["indirectness"]["by"] == "rule"}
