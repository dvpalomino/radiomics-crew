"""Synthesis: from checked extractions to pooled answers. Deterministic from end to end."""

from __future__ import annotations

import math
import re
from collections import defaultdict

import numpy as np

from .extraction import USABLE, studies
from .protocol import Outcome, Protocol, now
from .risk import judgements
from .stats.dta import fit_bivariate, logits
from .stats.effects import NotComputable, back_transform, compute_effect, transform
from .stats.models import Fit, fit, leave_one_out, sign_test, small_study_test
from .workspace import Workspace

PERFORMANCE = {"auc", "auc_difference", "sens_spec"}
_NOT_A_DATASET = {
    "",
    "none",
    "no",
    "na",
    "notreported",
    "notapplicable",
    "private",
    "inhouse",
    "institutional",
}


def _dataset_clusters(items: list[dict]) -> dict[str, str]:
    """Group studies that share a public dataset. Their patients overlap, so they are not independent."""
    parent = {s["study_id"]: s["study_id"] for s in items}

    def find(a: str) -> str:
        while parent[a] != a:
            a = parent[a]
        return a

    owner: dict[str, str] = {}
    for s in items:
        for name in re.split(r"[;,]", s["characteristics"].get("public_datasets", "")):
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if key in _NOT_A_DATASET or len(key) < 3:
                continue
            if key in owner:
                parent[find(s["study_id"])] = find(owner[key])
            else:
                owner[key] = s["study_id"]
    return {k: find(k) for k in parent}


def effect_rows(
    p: Protocol, items: list[dict], outcome: Outcome, **override
) -> tuple[list[dict], list[dict]]:
    """Effects ready to pool, and the excluded ones, each with its reason."""
    rows, dropped = [], []
    for s in items:
        for e in s["effects"]:
            if e["outcome_id"] != outcome.id:
                continue
            base = {
                "effect_id": e["effect_id"],
                "study_id": s["study_id"],
                "label": s["label"],
                "condition": e.get("condition") or "",
                "feature": e.get("feature") or "",
            }
            if e["check"] not in USABLE:
                dropped.append({**base, "reason": f"{e['check']}: {e['check_detail']}".strip(": ")})
                continue
            if outcome.measure in PERFORMANCE and "train" in (e.get("split") or "").lower():
                dropped.append({**base, "reason": "performance on training data"})
                continue
            try:
                eff = compute_effect(
                    outcome.measure,
                    e,
                    design_effect=override.get("design_effect", outcome.deff),
                    paired_correlation=override.get("paired_correlation", outcome.paired_correlation),
                )
            except NotComputable as exc:
                dropped.append({**base, "reason": f"no usable variance: {exc}", "value": e.get("value")})
                continue
            mods = {**s["characteristics"], **(e.get("moderators") or {})}
            if e["ibsi"]["family"]:
                mods.setdefault("feature_family", e["ibsi"]["family"])
            rows.append(
                {
                    **base,
                    "yi": eff.yi,
                    "vi": eff.vi,
                    "n": eff.n,
                    "how": eff.method,
                    "warnings": eff.warnings,
                    "check": e["check"],
                    "moderators": mods,
                    "preprint": s["record"]["preprint"],
                    "ibsi_code": e["ibsi"]["code"],
                }
            )
    return rows, dropped


def _arrays(rows: list[dict]):
    return [r["yi"] for r in rows], [r["vi"] for r in rows], [r["study_id"] for r in rows]


def _summary(f: Fit, measure: str) -> dict:
    def back(v: float) -> float:
        return float(back_transform(measure, float(v)))

    return {
        "estimate": back(f.beta[0]),
        "ci": [back(f.ci_low[0]), back(f.ci_high[0])],
        "pi": [back(f.pi[0]), back(f.pi[1])] if f.pi else None,
        "p": float(f.p[0]),
        "df": None if math.isinf(f.df[0]) else float(f.df[0]),
        "analysis_scale": {
            "estimate": float(f.beta[0]),
            "se": float(f.se[0]),
            "ci": [float(f.ci_low[0]), float(f.ci_high[0])],
            "pi": list(f.pi) if f.pi else None,
        },
        "tau2": f.tau2,
        "tau2_ci": list(f.tau2_ci) if f.tau2_ci else None,
        "omega2": f.omega2,
        "i2": f.i2,
        "q": f.q,
        "q_df": f.q_df,
        "q_p": f.q_p,
        "k_studies": f.k_studies,
        "k_effects": f.k_effects,
        "method": f.method,
        "notes": f.notes,
    }


def _number(text) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or "").replace(",", ""))
    return float(m.group()) if m else None


def moderator_analysis(rows: list[dict], outcome: Outcome, moderator, plan) -> dict:
    """Subgroup analysis or meta-regression, refused when the data cannot support it."""
    out = {"moderator": moderator.field, "type": moderator.type, "rationale": moderator.rationale}
    kw = {"rho": plan.within_study_correlation, "level": plan.confidence_level}
    if moderator.type == "number":
        used = [(r, v) for r in rows if (v := _number(r["moderators"].get(moderator.field))) is not None]
    else:
        used = [
            (r, v)
            for r in rows
            if (v := str(r["moderators"].get(moderator.field) or "").strip().lower())
            and v not in {"unclear", "not reported", "not applicable"}
        ]
    k = len({r["study_id"] for r, _ in used})
    if k < plan.min_studies_per_moderator:
        return {
            **out,
            "done": False,
            "why": f"{k} studies report it and the protocol requires {plan.min_studies_per_moderator}",
        }
    if moderator.type == "number":
        values = np.array([v for _, v in used])
        if np.ptp(values) == 0:
            return {**out, "done": False, "why": "the moderator does not vary"}
        x = np.column_stack([np.ones(len(used)), values - values.mean()])
        f = fit(*_arrays([r for r, _ in used]), x, ["intercept", moderator.field], **kw)
        return {
            **out,
            "done": True,
            "k_studies": k,
            "slope": float(f.beta[1]),
            "slope_ci": [float(f.ci_low[1]), float(f.ci_high[1])],
            "p": float(f.p[1]),
            "i2_residual": f.i2,
            "centred_at": float(values.mean()),
            "notes": f.notes,
        }
    by_level = defaultdict(set)
    for r, v in used:
        by_level[v].add(r["study_id"])
    levels = sorted((v for v, s in by_level.items() if len(s) >= 2), key=lambda v: (-len(by_level[v]), v))
    small = sorted(set(by_level) - set(levels))
    if len(levels) < 2:
        return {**out, "done": False, "why": "fewer than two categories have at least two studies"}
    keep = [(r, v) for r, v in used if v in levels]
    kept_rows = [r for r, _ in keep]
    cells = np.array([[float(v == level) for level in levels] for _, v in keep])
    try:
        means = fit(*_arrays(kept_rows), cells, levels, **kw)
        contrasts = np.column_stack([np.ones(len(keep)), cells[:, 1:]])
        test = fit(*_arrays(kept_rows), contrasts, ["reference", *levels[1:]], **kw)
    except ValueError as exc:
        return {**out, "done": False, "why": str(exc)}
    groups = [
        {
            "level": level,
            "k_studies": len(by_level[level]),
            "k_effects": sum(v == level for _, v in keep),
            "estimate": float(back_transform(outcome.measure, float(means.beta[i]))),
            "ci": [
                float(back_transform(outcome.measure, float(b[i]))) for b in (means.ci_low, means.ci_high)
            ],
        }
        for i, level in enumerate(levels)
    ]
    return {
        **out,
        "done": True,
        "k_studies": len({r["study_id"] for r in kept_rows}),
        "groups": groups,
        "p": test.f_p,
        "f": test.f_stat,
        "df": list(test.f_df) if test.f_df else None,
        "i2_residual": means.i2,
        "left_out": small,
        "notes": test.notes,
    }


def _holm(results: list[dict]) -> None:
    """Holm adjustment over the moderators that were tested."""
    tested = sorted((r for r in results if r.get("done") and r.get("p") is not None), key=lambda r: r["p"])
    running = 0.0
    for i, r in enumerate(tested):
        running = max(running, min(1.0, r["p"] * (len(tested) - i)))
        r["p_holm"] = running


def _sensitivity(p: Protocol, items: list[dict], outcome: Outcome, rows: list[dict], rob: dict) -> list[dict]:
    plan, m = p.synthesis, outcome.measure
    kw = {"rho": plan.within_study_correlation, "level": plan.confidence_level}
    out = []

    def add(name: str, subset: list[dict], study: list[str] | None = None, **over) -> None:
        ids = study or [r["study_id"] for r in subset]
        k = len(set(ids))
        if k < 2:
            out.append({"analysis": name, "done": False, "why": f"only {k} independent studies would remain"})
            return
        f = fit([r["yi"] for r in subset], [r["vi"] for r in subset], ids, **{**kw, **over})
        s = _summary(f, m)
        out.append(
            {"analysis": name, "done": True, **{x: s[x] for x in ("estimate", "ci", "pi", "i2", "k_studies")}}
        )

    risky = {k for k, v in rob.items() if v["overall"] == "high"}
    if any(r["study_id"] in risky for r in rows):
        add("Without studies at high risk of bias", [r for r in rows if r["study_id"] not in risky])
    if any(r["preprint"] for r in rows):
        add("Without preprints", [r for r in rows if not r["preprint"]])
    clusters = _dataset_clusters(items)
    if len({clusters[r["study_id"]] for r in rows}) < len({r["study_id"] for r in rows}):
        add(
            "Studies that share a public dataset treated as one",
            rows,
            [clusters[r["study_id"]] for r in rows],
        )
    if len(rows) > len({r["study_id"] for r in rows}):
        for rho in (0.2, 0.8):
            add(f"Within-study correlation {rho:g}", rows, rho=rho)
    if m == "proportion" and outcome.unit_of_analysis == "features":
        for deff in (1.0, 3 * outcome.deff):
            add(f"Design effect {deff:g}", effect_rows(p, items, outcome, design_effect=deff)[0])
    if m == "auc_difference":
        for r in (0.0, 0.8):
            add(
                f"Correlation between paired AUCs {r:g}",
                effect_rows(p, items, outcome, paired_correlation=r)[0],
            )
    return out


def _describe_unpooled(items: list[dict], outcome: Outcome) -> dict:
    """What can be said without a pooled estimate: the spread of values and the direction of effect."""
    values: dict[str, list[float]] = defaultdict(list)
    for s in items:
        for e in s["effects"]:
            if e["outcome_id"] != outcome.id or e["check"] not in USABLE:
                continue
            v = e.get("value")
            if v is None and e.get("events") is not None and e.get("total"):
                v = e["events"] / e["total"]
            if v is not None and outcome.measure in {"auc_difference", "mean_difference"}:
                v = v - e["value2"] if e.get("value2") is not None else None
            if v is not None:
                values[s["study_id"]].append(v)
    medians = {k: float(np.median(v)) for k, v in values.items()}  # one value per study
    out = {"per_study": medians}
    if medians:
        arr = np.array(list(medians.values()))
        out |= {
            "median": float(np.median(arr)),
            "range": [float(arr.min()), float(arr.max())],
            "iqr": [float(q) for q in np.percentile(arr, [25, 75])],
        }
        if outcome.null_value is not None:
            out["direction"] = sign_test([int(np.sign(v - outcome.null_value)) for v in arr])
    return out


def _accuracy(items: list[dict], outcome: Outcome) -> dict:
    """Bivariate model with one 2x2 table per study, preferring external test data."""
    rank = {"external test": 0, "internal test": 1, "not applicable": 2, "cross-validation": 3}
    rows, dropped = [], []
    for s in items:
        candidates = []
        for e in s["effects"]:
            if e["outcome_id"] != outcome.id:
                continue
            base = {
                "effect_id": e["effect_id"],
                "study_id": s["study_id"],
                "label": s["label"],
                "condition": e.get("condition") or "",
            }
            split = (e.get("split") or "").lower()
            if e["check"] not in USABLE:
                dropped.append({**base, "reason": f"{e['check']}: {e['check_detail']}".strip(": ")})
            elif "train" in split:
                dropped.append({**base, "reason": "performance on training data"})
            elif any(e.get(c) is None for c in ("tp", "fp", "fn", "tn")):
                dropped.append({**base, "reason": "no usable variance: 2x2 table not reported"})
            else:
                row = {**base, **{c: e[c] for c in ("tp", "fp", "fn", "tn")}}
                try:
                    y, v, _ = logits([e["tp"]], [e["fp"]], [e["fn"]], [e["tn"]])
                except NotComputable as exc:
                    dropped.append({**base, "reason": str(exc)})
                    continue
                row |= {"y": y[0].tolist(), "s": v[0].tolist()}
                candidates.append((rank.get(split, 2), row))
        candidates.sort(key=lambda c: c[0])
        rows += [c[1] for c in candidates[:1]]
        dropped += [
            {k: r[k] for k in ("effect_id", "study_id", "label", "condition")}
            | {"reason": "another table of the same study was used"}
            for _, r in candidates[1:]
        ]
    out: dict = {"effects": rows, "not_pooled": dropped, "k_studies": len(rows), "pooled": None}
    try:
        f = fit_bivariate(*([r[c] for r in rows] for c in ("tp", "fp", "fn", "tn"))) if rows else None
    except NotComputable as exc:
        return {**out, "why_not_pooled": str(exc)}
    if f is None or not f.converged:
        return {
            **out,
            "why_not_pooled": "the bivariate model did not converge"
            if f
            else "no study reported a 2x2 table",
        }
    sd = np.sqrt(np.diag(f.sigma))
    corr = float(f.sigma[0, 1] / (sd[0] * sd[1])) if sd.min() > 1e-6 else None
    out["pooled"] = {
        "sensitivity": f.sensitivity[0],
        "sensitivity_ci": list(f.sensitivity[1:]),
        "specificity": f.specificity[0],
        "specificity_ci": list(f.specificity[1:]),
        "lr_positive": f.lr_positive,
        "lr_negative": f.lr_negative,
        "diagnostic_or": f.diagnostic_or,
        "tau_sensitivity": float(sd[0]),
        "tau_specificity": float(sd[1]),
        "correlation": corr,
        "k_studies": f.k,
        "k_effects": f.k,
        "method": "Bivariate random effects, REML, normal approximation",
        "notes": (
            [f"0.5 added to the cells of {f.corrected} studies with an empty cell"] if f.corrected else []
        )
        + (
            [
                "the correlation between sensitivity and specificity is at its limit, so its value is unreliable"
            ]
            if corr is not None and abs(corr) > 0.99
            else []
        ),
        "mu": f.mu.tolist(),
        "mu_cov": f.mu_cov.tolist(),
        "sigma": f.sigma.tolist(),
    }
    return out


def analyse_outcome(p: Protocol, items: list[dict], outcome: Outcome, rob: dict) -> dict:
    head = {
        "id": outcome.id,
        "name": outcome.name,
        "measure": outcome.measure,
        "primary": outcome.primary,
        "null_value": outcome.null_value,
        "decision_threshold": outcome.decision_threshold,
        "unit_of_analysis": outcome.unit_of_analysis,
        "design_effect": outcome.deff,
        "unpooled": _describe_unpooled(items, outcome),
        "not_reported": sorted(
            {s["study_id"] for s in items}
            - {s["study_id"] for s in items for e in s["effects"] if e["outcome_id"] == outcome.id}
        ),
    }
    if outcome.measure == "sens_spec":
        return {
            **head,
            **_accuracy(items, outcome),
            "moderators": [],
            "sensitivity_analyses": [],
            "leave_one_out": [],
        }
    plan = p.synthesis
    rows, dropped = effect_rows(p, items, outcome)
    k = len({r["study_id"] for r in rows})
    out = {
        **head,
        "effects": rows,
        "not_pooled": dropped,
        "k_studies": k,
        "pooled": None,
        "moderators": [],
        "sensitivity_analyses": [],
        "leave_one_out": [],
        "small_study": None,
    }
    if k < plan.min_studies:
        out["why_not_pooled"] = (
            f"{k} studies with a usable estimate; the protocol requires {plan.min_studies}"
        )
        return out
    kw = {"rho": plan.within_study_correlation, "level": plan.confidence_level}
    model = fit(*_arrays(rows), **kw)
    out["pooled"] = _summary(model, outcome.measure)
    for r, w in zip(rows, model.weights, strict=True):
        r["weight"] = float(w)
    out["moderators"] = [moderator_analysis(rows, outcome, m, plan) for m in plan.moderators]
    _holm(out["moderators"])
    out["sensitivity_analyses"] = _sensitivity(p, items, outcome, rows, rob)
    out["leave_one_out"] = [
        {**r, **{x: float(back_transform(outcome.measure, r[x])) for x in ("estimate", "ci_low", "ci_high")}}
        for r in leave_one_out(*_arrays(rows), **kw)
    ]
    if k >= plan.min_studies_small_study_test:
        try:
            f, predictor = small_study_test(*_arrays(rows), n=[r["n"] for r in rows], **kw)
            out["small_study"] = {"p": float(f.p[1]), "slope": float(f.beta[1]), "predictor": predictor}
        except ValueError as exc:
            out["small_study"] = {"p": None, "why": str(exc)}
    return out


def run_synthesis(ws: Workspace) -> dict:
    from .certainty import rate

    p, items = ws.protocol(), studies(ws)
    rob = judgements(ws, items)
    # Several reports of one study are one study: their effects are pooled under the same id
    outcomes = [analyse_outcome(p, items, o, rob) for o in p.outcomes]
    for o, spec in zip(outcomes, p.outcomes, strict=True):
        o["certainty"] = rate(o, spec, rob, ws.human("certainty.csv"))
    clusters = _dataset_clusters(items)
    shared = defaultdict(list)
    for sid, c in clusters.items():
        shared[c].append(sid)
    results = {
        "at": now(),
        "protocol_sha256": p.digest(),
        "n_studies": len({s["study_id"] for s in items}),
        "outcomes": outcomes,
        "risk_of_bias": rob,
        "overlapping_datasets": [sorted(v) for v in shared.values() if len(v) > 1],
    }
    ws.write_json("results/results.json", results)
    export_for_r(ws, results)
    ws.log("synthesis", "done", outcomes=len(outcomes))
    return results


def export_for_r(ws: Workspace, results: dict) -> None:
    """Data and script to repeat the main analyses in R with metafor, without trusting this package."""
    rows = [
        {
            "outcome": o["id"],
            "study": r["study_id"],
            "label": r["label"],
            "effect": r["effect_id"],
            "yi": r["yi"],
            "vi": r["vi"],
            "n": r["n"],
            "condition": r["condition"],
            "how": r["how"],
        }
        for o in results["outcomes"]
        if o["measure"] != "sens_spec"
        for r in o["effects"]
    ]
    header = ["outcome", "study", "label", "effect", "yi", "vi", "n", "condition", "how"]
    ws.write_csv("results/effects.csv", rows, header)
    rho = ws.protocol().synthesis.within_study_correlation
    ws.path("results/check_in_R.R").write_text(
        f"""# Independent check of the pooled estimates. Run from this folder: Rscript check_in_R.R
# yi and vi are on the analysis scale (Fisher z, logit or log, depending on the measure).
library(metafor)
d <- read.csv("effects.csv")
for (o in unique(d$outcome)) {{
  x <- d[d$outcome == o, ]
  k <- length(unique(x$study))
  cat("\\n==", o, ":", nrow(x), "effects from", k, "studies\\n")
  if (k < 2) next
  if (nrow(x) == k) {{
    m <- rma(yi, vi, data = x, method = "REML", test = "knha")
    if (k == 2 || m$tau2 == 0) m <- rma(yi, vi, data = x, method = "REML")
    print(m)
  }} else {{
    x <- x[order(x$study), ]
    x$vi <- ave(x$vi, x$study)  # average variance per study, which avoids negative weights
    V <- vcalc(vi, cluster = study, obs = effect, data = x, rho = {rho})
    m <- rma.mv(yi, V, random = ~ 1 | study / effect, data = x)
    print(m)
    if (requireNamespace("clubSandwich", quietly = TRUE)) print(robust(m, cluster = x$study, clubSandwich = TRUE))
  }}
}}
""",
        encoding="utf-8",
    )


def on_analysis_scale(measure: str, value: float | None) -> float | None:
    if value is None:
        return None
    try:
        return transform(measure, value)
    except NotComputable:
        return None
