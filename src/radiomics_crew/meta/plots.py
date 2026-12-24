"""Publication figures: PRISMA flow, forest, funnel, risk of bias, and the ROC plane."""

from __future__ import annotations

import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.patches import FancyBboxPatch, Polygon  # noqa: E402

from .risk import LEVELS  # noqa: E402
from .stats.effects import MEASURES, back_transform, expit  # noqa: E402

INK, MUTED, RULE, BLUE = "#1a1a19", "#5f5e5a", "#d3d1c7", "#2a78d6"
# Status colours always travel with their symbol, so the figure survives greyscale printing
RISK = {"low": ("#0ca30c", "+"), "some concerns": ("#fab219", "?"), "high": ("#d03b3b", "\u2212")}
MAX_ROWS = 60

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 9,
        "axes.edgecolor": MUTED,
        "text.color": INK,
        "axes.labelcolor": INK,
        "xtick.color": MUTED,
        "ytick.color": MUTED,
        "svg.fonttype": "none",
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def _save(fig, folder: Path, name: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    fig.savefig(folder / f"{name}.svg", bbox_inches="tight")
    fig.savefig(folder / f"{name}.png", bbox_inches="tight", dpi=200)
    plt.close(fig)
    return f"figures/{name}.png"


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "\u2026"


def fmt(x: float) -> str:
    if x is None or not math.isfinite(x):
        return "n/a"
    return f"{x:.2f}" if abs(x) < 100 else f"{x:.0f}"


def forest(o: dict, folder: Path) -> str:
    """Forest plot on the analysis scale, labelled on the natural one."""
    m, pooled = o["measure"], o["pooled"]
    rows = sorted(o["effects"], key=lambda r: (r["study_id"], r["effect_id"]))
    hidden = max(0, len(rows) - MAX_ROWS)
    if hidden:  # too many effects to read: one row per study, its inverse-variance mean
        by: dict[str, list[dict]] = {}
        for r in rows:
            by.setdefault(r["study_id"], []).append(r)
        rows = []
        for rs in by.values():
            w = np.array([1 / r["vi"] for r in rs])
            # Effects within a study are correlated, so the mean keeps the typical variance of one effect
            rows.append(
                {
                    **rs[0],
                    "yi": float(np.average([r["yi"] for r in rs], weights=w)),
                    "vi": float(np.median([r["vi"] for r in rs])),
                    "weight": sum(r.get("weight", 0) for r in rs),
                    "condition": f"{len(rs)} effects, averaged",
                }
            )
    k = len(rows)
    height = 1.5 + 0.27 * (k + 3)
    fig, ax = plt.subplots(figsize=(9.2, height))
    ax.set_position([0.44, 0.75 / height, 0.32, 1 - 1.35 / height])
    lo = [r["yi"] - 1.96 * math.sqrt(r["vi"]) for r in rows]
    hi = [r["yi"] + 1.96 * math.sqrt(r["vi"]) for r in rows]
    scale = pooled["analysis_scale"]
    ends = [*lo, *hi, *scale["ci"], *(scale["pi"] or [])]
    left, right = np.percentile(ends, 1), np.percentile(ends, 99)
    pad = 0.06 * (right - left or 1)
    ax.set_xlim(left - pad, right + pad)
    biggest = max((r.get("weight") or 1) for r in rows)
    trans = ax.get_yaxis_transform()
    for i, r in enumerate(rows):
        y = k - i + 2
        a, b = max(lo[i], left - pad), min(hi[i], right + pad)
        ax.plot([a, b], [y, y], color=INK, lw=1, solid_capstyle="butt")
        for limit, edge, mark in ((lo[i], left - pad, "<"), (hi[i], right + pad, ">")):
            if (mark == "<" and limit < edge) or (mark == ">" and limit > edge):
                ax.plot(edge, y, marker=mark, color=INK, ms=4, clip_on=False)
        size = 3.5 + 6 * math.sqrt(max(r.get("weight") or 0, 0) / biggest)
        ax.plot(r["yi"], y, "s", color=BLUE, ms=size, mec="white", mew=0.6)
        ax.text(-1.36, y, _short(f"{r['label']} [{r['study_id']}]", 27), transform=trans, va="center")
        ax.text(
            -0.72,
            y,
            _short(r["condition"] or r.get("feature") or "", 40),
            transform=trans,
            va="center",
            color=MUTED,
            fontsize=8,
        )
        natural = [back_transform(m, v) for v in (r["yi"], lo[i], hi[i])]
        ax.text(
            1.04, y, f"{fmt(natural[0])} [{fmt(natural[1])}, {fmt(natural[2])}]", transform=trans, va="center"
        )
        ax.text(1.72, y, f"{r.get('weight', 0):.1f}%", transform=trans, va="center", ha="right", color=MUTED)
    ax.axhline(2.2, color=RULE, lw=0.8)
    e, (c0, c1) = scale["estimate"], scale["ci"]
    ax.add_patch(Polygon([(c0, 1.3), (e, 1.62), (c1, 1.3), (e, 0.98)], closed=True, color=BLUE, lw=0))
    ax.text(-1.36, 1.3, "Random-effects estimate, 95% CI", transform=trans, va="center", weight="bold")
    ax.text(
        1.04,
        1.3,
        f"{fmt(pooled['estimate'])} [{fmt(pooled['ci'][0])}, {fmt(pooled['ci'][1])}]",
        transform=trans,
        va="center",
        weight="bold",
    )
    if scale["pi"]:
        ax.plot(scale["pi"], [0.4, 0.4], color=BLUE, lw=2, solid_capstyle="butt")
        ax.text(-1.36, 0.4, "95% prediction interval", transform=trans, va="center")
        ax.text(1.04, 0.4, f"[{fmt(pooled['pi'][0])}, {fmt(pooled['pi'][1])}]", transform=trans, va="center")
    ax.axvline(e, color=BLUE, lw=0.8, ls=(0, (3, 3)), zorder=0)
    if o["null_value"] is not None:
        from .synthesis import on_analysis_scale

        null = on_analysis_scale(m, o["null_value"])
        if null is not None and left - pad < null < right + pad:
            ax.axvline(null, color=MUTED, lw=0.8, zorder=0)
    top = k + 3
    for x, text, ha in (
        (-1.36, "Study", "left"),
        (-0.72, "Condition", "left"),
        (1.04, "Estimate [95% CI]", "left"),
        (1.72, "Weight", "right"),
    ):
        ax.text(x, top, text, transform=trans, va="center", ha=ha, weight="bold")
    ax.set_ylim(-0.1, top + 0.4)
    ax.set_yticks([])
    ax.spines["left"].set_visible(False)
    ticks = [t for t in ax.get_xticks() if left - pad <= t <= right + pad]
    if m not in {"mean", "mean_difference", "smd", "auc_difference"}:
        ax.set_xticks(ticks, [fmt(back_transform(m, t)) for t in ticks])
    ax.set_xlabel(MEASURES[m])
    note = f"I\u00b2 = {pooled['i2']:.0f}%, \u03c4\u00b2 = {pooled['tau2']:.3g} (analysis scale), {pooled['k_studies']} studies, {pooled['k_effects']} effects"
    ax.text(
        -1.36, -0.55 / (0.27 * (k + 3.5)), note, transform=ax.transAxes, color=MUTED, fontsize=8, va="top"
    )
    return _save(fig, folder, f"forest_{o['id']}")


def funnel(o: dict, folder: Path) -> str:
    m, scale = o["measure"], o["pooled"]["analysis_scale"]
    y, se = np.array([r["yi"] for r in o["effects"]]), np.sqrt([r["vi"] for r in o["effects"]])
    fig, ax = plt.subplots(figsize=(5.4, 4.2))
    top = se.max() * 1.08
    for z, style in ((1.96, "-"), (2.58, (0, (3, 3)))):
        ax.plot(
            [scale["estimate"] - z * top, scale["estimate"], scale["estimate"] + z * top],
            [top, 0, top],
            color=MUTED,
            lw=0.8,
            ls=style,
        )
    ax.axvline(scale["estimate"], color=BLUE, lw=0.8, ls=(0, (3, 3)))
    ax.plot(y, se, "o", color=BLUE, ms=6.5, mec="white", mew=0.8, ls="")
    ax.set_ylim(top, 0)
    ticks = ax.get_xticks()
    limits = ax.get_xlim()
    if m not in {"mean", "mean_difference", "smd", "auc_difference"}:
        ax.set_xticks(ticks, [fmt(back_transform(m, t)) for t in ticks])
    ax.set_xlim(limits)
    ax.set_xlabel(MEASURES[m])
    ax.set_ylabel("Standard error (analysis scale)")
    return _save(fig, folder, f"funnel_{o['id']}")


def roc_plane(o: dict, folder: Path) -> str:
    f = o["pooled"]
    fig, ax = plt.subplots(figsize=(4.8, 4.8))
    for r in o["effects"]:
        n = r["tp"] + r["fp"] + r["fn"] + r["tn"]
        ax.plot(
            1 - expit(r["y"][1]),
            expit(r["y"][0]),
            "o",
            mfc="none",
            mec=INK,
            mew=0.9,
            ms=4 + 0.35 * math.sqrt(n),
        )
    mu, crit = np.array(f["mu"]), math.sqrt(-2 * math.log(0.05))
    angle = np.linspace(0, 2 * np.pi, 200)
    cov = np.array(f["mu_cov"])
    for matrix, style, label in (
        (cov, "-", "95% confidence region"),
        (cov + np.array(f["sigma"]), (0, (4, 3)), "95% prediction region"),
    ):
        val, vec = np.linalg.eigh(matrix)
        pts = mu[:, None] + crit * (vec * np.sqrt(np.clip(val, 0, None))) @ np.vstack(
            [np.cos(angle), np.sin(angle)]
        )
        ax.plot(
            [1 - expit(b) for b in pts[1]],
            [expit(a) for a in pts[0]],
            color=BLUE,
            lw=1.4,
            ls=style,
            label=label,
        )
    ax.plot(
        1 - f["specificity"],
        f["sensitivity"],
        "s",
        color=BLUE,
        ms=8,
        mec="white",
        ls="",
        label="Summary point",
    )
    ax.plot([0, 1], [0, 1], color=RULE, lw=0.8, zorder=0)
    ax.set(xlim=(0, 1), ylim=(0, 1), xlabel="1 \u2212 specificity", ylabel="Sensitivity", aspect="equal")
    ax.legend(frameon=False, loc="lower right", fontsize=8)
    return _save(fig, folder, f"roc_{o['id']}")


def risk_table(rob: dict, tool: dict, labels: dict[str, str], folder: Path) -> str:
    ids, domains = sorted(rob), [d["id"] for d in tool["domains"]]
    cols = [*domains, "Overall"]
    height = 0.9 + 0.3 * len(ids) + 0.2 * len(domains)
    fig, ax = plt.subplots(figsize=(6.6, height))
    for i, sid in enumerate(ids):
        ax.text(-0.6, i, _short(f"{labels.get(sid, '')} [{sid}]", 34), ha="right", va="center")
        for j, d in enumerate(cols):
            level = rob[sid]["overall"] if d == "Overall" else rob[sid]["domains"].get(d)
            if level is None:
                continue
            colour, symbol = RISK[level]
            ax.plot(j, i, "o", ms=13, color=colour, mec="white")
            ax.text(
                j,
                i,
                symbol,
                ha="center",
                va="center",
                weight="bold",
                color=INK if level != "high" else "white",
            )
    ax.set(xlim=(-0.5, len(cols) - 0.5), ylim=(len(ids) - 0.4, -0.6), yticks=[])
    ax.set_xticks(range(len(cols)), cols)
    ax.xaxis.tick_top()
    ax.tick_params(length=0, labelcolor=INK)
    for s in ax.spines.values():
        s.set_visible(False)
    legend = "   ".join(f"{RISK[lv][1]} {lv}" for lv in LEVELS)
    text = "\n".join([*(f"{d['id']}  {d['name']}" for d in tool["domains"]), legend])
    ax.text(-0.5, len(ids) - 0.3, text, va="top", fontsize=8, color=MUTED)
    return _save(fig, folder, "risk_of_bias")


def prisma(c: dict, folder: Path) -> str:
    """PRISMA 2020 flow diagram, version for databases and other methods."""
    fig, ax = plt.subplots(figsize=(9, 8.4))
    ax.set(xlim=(0, 100), ylim=(0, 100))
    ax.axis("off")

    def box(x, y, w, h, text, fill="white"):
        ax.add_patch(
            FancyBboxPatch(
                (x, y - h), w, h, boxstyle="round,pad=0,rounding_size=0.8", fc=fill, ec=MUTED, lw=0.9
            )
        )
        ax.text(x + 1.4, y - h / 2, text, va="center", fontsize=8.3, linespacing=1.45)

    def arrow(x0, y0, x1, y1):
        ax.annotate("", (x1, y1), (x0, y0), arrowprops={"arrowstyle": "-|>", "color": MUTED, "lw": 0.9})

    sources = "\n".join(f"   {_short(k, 26)}: {v:,}" for k, v in c["by_source"].items()) or "   none"
    top = 5 + 2.6 * max(1, len(c["by_source"]))
    y1 = 97
    box(8, y1, 40, top, f"Records identified: {c['identified']:,}\n{sources}")
    removed = f"Records removed before screening:\n   duplicates: {c['duplicates']:,}\n   removed by rule: {c['auto_excluded']:,}"
    box(56, y1, 42, 9, removed)
    arrow(48, y1 - 4.5, 56, y1 - 4.5)
    y2 = y1 - top - 5
    box(8, y2, 40, 6, f"Records screened: {c['screened']:,}")
    box(56, y2, 42, 6, f"Records excluded: {c['excluded_abstract']:,}")
    y3 = y2 - 12
    box(8, y3, 40, 6, f"Reports sought for retrieval: {c['sought']:,}")
    box(56, y3, 42, 6, f"Reports not retrieved: {c['not_retrieved']:,}")
    y4 = y3 - 12
    reasons = list(c["fulltext_reasons"].items())
    lines = "\n".join(f"   {_short(k, 44)}: {v:,}" for k, v in reasons[:8])
    if len(reasons) > 8:
        lines += f"\n   other reasons: {sum(v for _, v in reasons[8:]):,}"
    h = 5 + 2.6 * min(9, len(reasons))
    box(8, y4, 40, 6, f"Reports assessed for eligibility: {c['assessed']:,}")
    box(
        56,
        y4,
        42,
        max(6, h),
        f"Reports excluded: {c['excluded_fulltext']:,}" + (f"\n{lines}" if lines else ""),
    )
    pending = c["pending_abstract"] + c["pending_fulltext"]
    y5 = min(y4 - 12, y4 - max(6, h) - 4)
    box(
        8,
        y5,
        40,
        9,
        f"Studies included: {c['studies']:,}\nReports of included studies: {c['reports']:,}"
        f"\nStudies in a meta-analysis: {c['studies_pooled']:,}",
        "#eef4fc",
    )
    for a, b, ha in ((y1 - top, y2, 0), (y2 - 6, y3, 0), (y3 - 6, y4, 0), (y4 - 6, y5, 0)):
        arrow(28, a, 28, b + ha)
    for y in (y2, y3, y4):
        arrow(48, y - 3, 56, y - 3)
    for y, text in ((y1 - top / 2, "Identification"), (y3 - 3, "Screening"), (y5 - 4.5, "Included")):
        ax.text(3, y, text, rotation=90, va="center", ha="center", weight="bold", color=MUTED)
    if pending:
        ax.text(
            8,
            y5 - 12,
            f"Unfinished: {pending:,} records still await a decision.",
            color="#a32d2d",
            fontsize=9,
        )
    ax.set_ylim(y5 - 15, 99)
    return _save(fig, folder, "prisma_flow")
