"""The review report: PRISMA 2020 structure, every number taken from the stored results."""

from __future__ import annotations

from collections import Counter

from .. import __version__
from ..settings import settings
from . import plots
from .conclusions import SECTIONS
from .extraction import USABLE, studies
from .protocol import Protocol, now
from .risk import load_instrument, risk_agreement
from .screening import decisions, screening_agreement, validate_against_human, write_missing
from .search import latest_log, load_records, recall_check
from .stats.effects import MEASURES
from .workspace import Workspace, WorkspaceError

fmt = plots.fmt


def flow_counts(ws: Workspace, results: dict | None = None) -> dict:
    records, log = load_records(ws), [r for r in latest_log(ws) if r["status"] == "ok"]
    ab, ft = decisions(ws, "abstract"), decisions(ws, "fulltext")
    status = ws.latest("fulltext/status.jsonl", "record_id")
    by_source: Counter = Counter()
    for r in log:
        by_source[r["database"]] += r["retrieved"]
    auto = [d for d in ab.values() if d.get("by") == "rule"]
    passed = [i for i, d in ab.items() if d["decision"] in {"include", "unclear"}]
    got = [i for i in passed if status.get(i, {}).get("status") == "retrieved" or i in ft]
    texts = {
        c.id: c.text
        for c in ws.protocol(require_lock=False).exclude + ws.protocol(require_lock=False).include
    }
    reasons: Counter = Counter()
    for i in passed:
        if ft.get(i, {}).get("decision") == "exclude":
            code = ft[i].get("criterion") or "other"
            reasons[f"{code} {texts.get(code, '')}".strip()] += 1
    reports = [i for i in passed if ft.get(i, {}).get("decision") == "include"]
    pooled = {r["study_id"] for o in (results or {}).get("outcomes", []) if o["pooled"] for r in o["effects"]}
    identified = sum(by_source.values())
    return {
        "identified": identified,
        "by_source": dict(by_source),
        "duplicates": max(0, identified - len(records)),
        "auto_excluded": len(auto),
        "screened": len(ab) - len(auto),
        "excluded_abstract": sum(d["decision"] == "exclude" for d in ab.values()) - len(auto),
        "pending_abstract": len(records) - len(ab),
        "sought": len(passed),
        "not_retrieved": len(passed) - len(got),
        "assessed": sum(i in ft for i in got),
        "excluded_fulltext": sum(reasons.values()),
        "fulltext_reasons": dict(reasons.most_common()),
        "pending_fulltext": sum(i not in ft or ft[i]["decision"] == "unclear" for i in got),
        "reports": len(reports),
        "studies": len({s["study_id"] for s in studies(ws)}),
        "studies_pooled": len(pooled),
    }


def _cell(text) -> str:
    return " ".join(str(text if text not in (None, "") else "not reported").split()).replace("|", "\\|")


def _table(header: list[str], rows: list[list]) -> str:
    if not rows:
        return "_None._\n"
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return "\n".join(out + ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]) + "\n"


def _p(p: float | None) -> str:
    return "not available" if p is None else "< 0.001" if p < 0.001 else f"= {p:.3f}"


def _cell_p(p: float | None) -> str:
    return _p(p).removeprefix("= ")


def _level(o: dict) -> str:
    return o["certainty"]["level"] + (" (provisional)" if o["certainty"]["provisional"] else "")


def _interval(ci) -> str:
    return f"{fmt(ci[0])} to {fmt(ci[1])}" if ci else "not available"


def _kappa(a: dict) -> str:
    if not a["n"]:
        return "not available"
    k = f"{a['kappa']:.2f}" if a["kappa"] is not None else "undefined, no variation"
    return f"{100 * a['agreement']:.0f}% agreement, kappa {k} (n = {a['n']})"


def _headline(o: dict) -> str:
    f = o["pooled"]
    if f is None:
        u = o["unpooled"]
        if not u["per_study"]:
            return "no usable data"
        return f"not pooled; median {fmt(u['median'])}, range {_interval(u['range'])}, {len(u['per_study'])} studies"
    if o["measure"] == "sens_spec":
        return (
            f"sensitivity {fmt(f['sensitivity'])} ({_interval(f['sensitivity_ci'])}), "
            f"specificity {fmt(f['specificity'])} ({_interval(f['specificity_ci'])})"
        )
    return f"{fmt(f['estimate'])} (95% CI {_interval(f['ci'])})"


def _outcome_section(o: dict, conclusions: dict | None, figures: list[str]) -> str:
    out = [f"### {o['name']}{' (primary)' if o['primary'] else ''}\n"]
    text = (conclusions or {}).get("by_outcome", {}).get(o["id"])
    if text:
        out.append(text + "\n")
    f = o["pooled"]
    out.append(f"**Result:** {_headline(o)}. **Certainty:** {_level(o)}.\n")
    if f and o["measure"] != "sens_spec":
        rows = [
            ["Studies / effects", f"{f['k_studies']} / {f['k_effects']}"],
            ["Model", f["method"]],
            ["95% prediction interval", _interval(f["pi"])],
            ["I\u00b2", f"{f['i2']:.0f}%"],
            [
                "\u03c4\u00b2 between studies (analysis scale)",
                f"{f['tau2']:.4g}"
                + (f" ({f['tau2_ci'][0]:.3g} to {f['tau2_ci'][1]:.3g})" if f["tau2_ci"] else ""),
            ],
            ["Cochran's Q", f"{f['q']:.1f} on {f['q_df']} df, p {_p(f['q_p'])}"],
        ]
        if f["k_effects"] > f["k_studies"]:
            rows.insert(5, ["Variance within studies", f"{f['omega2']:.4g}"])
        if o["unit_of_analysis"] == "features" and o["measure"] == "proportion":
            rows.append(["Design effect for correlated features", f"{o['design_effect']:g}"])
        out.append(_table(["Statistic", "Value"], rows))
    elif f:
        rows = [
            ["Studies", f["k_studies"]],
            ["Model", f["method"]],
            ["Positive likelihood ratio", fmt(f["lr_positive"])],
            ["Negative likelihood ratio", fmt(f["lr_negative"])],
            ["Diagnostic odds ratio", fmt(f["diagnostic_or"])],
        ]
        out.append(_table(["Statistic", "Value"], rows))
    else:
        out.append(f"No meta-analysis: {o.get('why_not_pooled', 'not possible')}.\n")
        d = o["unpooled"].get("direction")
        if d and d["p"] is not None:
            out.append(
                f"Direction of effect: {d['favour_first']} studies above the null value and "
                f"{d['favour_second']} below (sign test p {_p(d['p'])}).\n"
            )
    for note in (f or {}).get("notes", []):
        out.append(f"Note: {note}.\n")
    out += [f"![{o['name']}]({path})\n" for path in figures]
    if o["moderators"]:
        out.append("**Moderators set in the protocol**\n")
        rows = []
        for m in o["moderators"]:
            if not m["done"]:
                rows.append([m["moderator"], f"not analysed: {m['why']}", "-", "-"])
            elif m["type"] == "number":
                rows.append(
                    [
                        m["moderator"],
                        f"slope {m['slope']:.3g} ({m['slope_ci'][0]:.3g} to "
                        f"{m['slope_ci'][1]:.3g}) per unit, analysis scale",
                        _cell_p(m["p"]),
                        _cell_p(m.get("p_holm")),
                    ]
                )
            else:
                g = "; ".join(
                    f"{x['level']}: {fmt(x['estimate'])} ({_interval(x['ci'])}), {x['k_studies']} studies"
                    for x in m["groups"]
                )
                rows.append([m["moderator"], g, _cell_p(m["p"]), _cell_p(m.get("p_holm"))])
        out.append(_table(["Moderator", "Result", "p", "p (Holm)"], rows))
    if o["sensitivity_analyses"]:
        out.append("**Sensitivity analyses**\n")
        out.append(
            _table(
                ["Analysis", "Estimate (95% CI)", "Studies"],
                [
                    [
                        s["analysis"],
                        f"{fmt(s['estimate'])} ({_interval(s['ci'])})"
                        if s["done"]
                        else f"not possible: {s['why']}",
                        s.get("k_studies", ""),
                    ]
                    for s in o["sensitivity_analyses"]
                ],
            )
        )
    if o["leave_one_out"]:
        es = [r["estimate"] for r in o["leave_one_out"]]
        out.append(
            f"Leaving out one study at a time, the estimate stays between {fmt(min(es))} and {fmt(max(es))}.\n"
        )
    t = o.get("small_study")
    if f and o["measure"] != "sens_spec":
        out.append(
            f"Small-study effects: p {_p(t['p'])} (regression on {t['predictor']}).\n"
            if t and t.get("p") is not None
            else "Small-study effects were not tested because there are too few studies.\n"
        )
    if o["not_pooled"]:
        reasons = Counter(r["reason"].split(":")[0] for r in o["not_pooled"])
        out.append(
            f"{len(o['not_pooled'])} extracted effects did not enter the analysis ("
            + "; ".join(f"{k}: {v}" for k, v in reasons.most_common())
            + "). They are listed in `excluded_effects.csv`.\n"
        )
    if o["not_reported"]:
        out.append(f"Studies that do not report this outcome: {', '.join(o['not_reported'])}.\n")
    return "\n".join(out)


def _checks(
    ws: Workspace, results: dict, counts: dict, conclusions: dict | None
) -> tuple[list[str], list[str]]:
    """What still separates this from a review that can be submitted. Returns (blocking, advisory)."""
    p, blocking, advice = ws.protocol(require_lock=False), [], []
    log, recall = latest_log(ws), recall_check(ws)
    for r in log:
        if r["status"] == "failed":
            blocking.append(f"The search in {r['database']} failed: {r['error'][:140]}")
        elif r.get("truncated"):
            blocking.append(
                f"{r['database']} matched {r['total']:,} records and only {r['retrieved']:,} were read. "
                "Raise max_per_database or narrow the search."
            )
    if counts["pending_abstract"] or counts["pending_fulltext"]:
        blocking.append(
            f"{counts['pending_abstract'] + counts['pending_fulltext']} records still await a decision."
        )
    if recall["missing"]:
        blocking.append(
            f"The search missed {len(recall['missing'])} of {recall['known']} known studies: "
            f"{', '.join(recall['missing'][:8])}."
        )
    elif not recall["known"]:
        advice.append(
            "No known studies were listed in the protocol, so the recall of the search is unmeasured."
        )
    if counts["not_retrieved"]:
        blocking.append(
            f"{counts['not_retrieved']} full texts were not obtained. Add the PDFs listed in "
            "`fulltext/missing.csv`."
        )
    items = studies(ws)
    checks = [e["check"] for s in items for e in s["effects"]]
    failed = sum(c not in USABLE and not c.startswith("dropped") for c in checks)
    person = sum("person" in c for c in checks)
    if checks and person < len(checks):
        blocking.append(
            f"A person has checked {person} of {len(checks)} extracted effects. Use "
            "`extraction_to_check.csv` and record it in `human/extraction.csv`."
        )
    if failed:
        advice.append(f"{failed} effects are left out because their quotation could not be confirmed.")
    if any(not s["extracted"] for s in items):
        blocking.append(f"{sum(not s['extracted'] for s in items)} included studies have no extraction.")
    if cut := [s["study_id"] for s in items if s["text_truncated"]]:
        advice.append(
            f"The text of {', '.join(cut)} was cut to fit; raise RC_MAX_FULLTEXT_CHARS and extract again."
        )
    v = validate_against_human(ws)
    if v is None:
        blocking.append(
            "Screening has not been validated against a person: `meta sample`, fill the sheet, then `meta report`."
        )
    elif v["estimated_sensitivity"] is not None and v["estimated_sensitivity"] < 0.95:
        blocking.append(
            f"Estimated screening sensitivity is {100 * v['estimated_sensitivity']:.0f}%, below 95%. "
            "Clarify the criteria and screen again."
        )
    if any(o["certainty"]["provisional"] for o in results["outcomes"]):
        blocking.append(
            "Indirectness is unrated, so the certainty ratings are provisional: `human/certainty.csv`."
        )
    lock = ws.lock_info()
    if not p.registration:
        blocking.append(
            "The protocol has no registration number. PROSPERO accepts reviews with a health outcome; "
            "methodological reviews usually go to OSF."
        )
    if lock and lock["amendments"]:
        late = [a for a in lock["amendments"] if a["stage"] not in {"before search", "after search"}]
        if late:
            advice.append(f"{len(late)} protocol amendments were made after screening began; explain them.")
    if results["overlapping_datasets"]:
        groups = "; ".join(", ".join(g) for g in results["overlapping_datasets"])
        advice.append(f"These studies share a public dataset, so their patients may overlap: {groups}.")
    if results["protocol_sha256"] != p.digest():
        blocking.append("The protocol changed after the synthesis. Run `meta synthesize` again.")
    if conclusions is None:
        blocking.append("The conclusions have not been written: `meta conclude`.")
    elif conclusions["results_at"] != results["at"]:
        blocking.append("The conclusions predate the current results. Run `meta conclude` again.")
    elif conclusions["removed_sentences"]:
        advice.append(
            f"{len(conclusions['removed_sentences'])} sentences were removed from the conclusions because "
            "they contained numbers or citations that are not in the results."
        )
    return blocking, advice


def _readers(ws: Workspace) -> str:
    """Who read what, from the stored decisions and not from the intended design."""
    screening = [
        r
        for r in ws.latest("screening.jsonl", "record_id", "stage").values()
        if r.get("by") != "rule" and r.get("vote_a")
    ]
    stages = {
        "titles and abstracts": [bool(r.get("vote_b")) for r in screening if r["stage"] == "abstract"],
        "full texts": [bool(r.get("vote_b")) for r in screening if r["stage"] == "fulltext"],
        "extractions": [
            bool(r.get("agreement")) for r in ws.latest("extraction.jsonl", "record_id").values()
        ],
        "risk of bias assessments": [
            any(x.get("b") for x in r["answers"])
            for r in ws.latest("risk_of_bias.jsonl", "record_id").values()
        ],
    }
    single = {name: (v.count(False), len(v)) for name, v in stages.items() if False in v}
    out = ""
    if any(True in v for v in stages.values()):
        second = settings.second_model or settings.model
        out += (
            f"Two language-model reviewers with different instructions (`{settings.model}` and `{second}`) worked "
            f"independently, and a third (`{settings.manager_model}`) settled disagreements against the source text. "
        )
        if second == settings.model:
            out += (
                "Both reviewers used the same model, so their errors are not independent and their agreement "
                "overstates reliability. "
            )
    if single:
        who = sorted({r["by"] for r in screening if not r.get("vote_b") and r.get("by")})
        out += (
            "**There was one reader, with no second reading, for "
            + "; ".join(f"{n} of {total} {name}" for name, (n, total) in single.items())
            + ".** "
            + (f"Recorded as: {', '.join(who)}. " if who else "")
        )
    return out


def _methods(ws: Workspace, p: Protocol, tool: dict) -> str:
    lock, plan = ws.lock_info(), p.synthesis
    lines = [
        f"The protocol was fixed on {lock['locked_at'][:10]} (SHA-256 `{lock['sha256'][:16]}`), with "
        f"{len(lock['amendments'])} amendments. Registration: {p.registration or 'none'}.\n"
        if lock
        else "**The protocol was not locked.**\n",
        *(
            f"- Amendment {a['at'][:10]}, {a['stage']}: {a['reason']}"
            for a in (lock or {}).get("amendments", [])
        ),
        "\n### Eligibility\n",
        *(f"- {c.id}: {c.text}" for c in p.include),
        *(f"- {c.id}: {c.text}" for c in p.exclude),
        "\n### Search\n",
        _table(
            ["Source", "Date", "Matched", "Read", "Query"],
            [
                [
                    r["database"],
                    r["at"][:10],
                    r["total"] if r["status"] == "ok" else "failed",
                    r.get("retrieved", 0),
                    f"`{r['query']}`",
                ]
                for r in latest_log(ws)
            ],
        ),
        "### Selection, extraction and risk of bias\n",
        _readers(ws)
        + "An extracted number was used only if the quoted passage was found in the paper and contained the number, "
        "or if a person confirmed it. Decisions by people replace those of the agents.\n",
        f"Risk of bias: {tool['name']}. {tool['source']} A domain is at high risk when a critical question is "
        "answered no, and the overall rating is the worst domain.\n",
        "### Synthesis\n",
        "Random-effects models were fitted by REML. With one effect per study, intervals use the "
        "Hartung-Knapp-Sidik-Jonkman method, or the Wald method when there are two studies or no estimated "
        "heterogeneity. With several effects per study, a correlated and hierarchical effects model was used, assuming "
        f"a within-study correlation of {plan.within_study_correlation:g} and the average sampling variance of each "
        "study, which avoids negative weights, with CR2 cluster-robust variance and "
        f"Satterthwaite degrees of freedom. At least {plan.min_studies} studies were required to pool, "
        f"{plan.min_studies_per_moderator} to analyse a moderator and {plan.min_studies_small_study_test} to test for "
        "small-study effects. Moderator p-values carry a Holm adjustment. Certainty follows the GRADE domains with the "
        "explicit rules printed in the certainty table.\n",
        _table(
            ["Outcome", "Measure", "Definition", "Null value", "Decision threshold"],
            [
                [
                    o.name,
                    MEASURES[o.measure],
                    o.definition,
                    "none" if o.null_value is None else f"{o.null_value:g}",
                    "none" if o.decision_threshold is None else f"{o.decision_threshold:g}",
                ]
                for o in p.outcomes
            ],
        ),
    ]
    return "\n".join(lines)


PRISMA_ITEMS = [
    ("1", "Title", "auto"),
    ("2", "Abstract", "person"),
    ("3", "Rationale", "person"),
    ("4", "Objectives", "auto"),
    ("5", "Eligibility criteria", "auto"),
    ("6", "Information sources", "auto"),
    ("7", "Search strategy", "auto"),
    ("8", "Selection process", "auto"),
    ("9", "Data collection process", "auto"),
    ("10", "Data items", "auto"),
    ("11", "Risk of bias assessment", "auto"),
    ("12", "Effect measures", "auto"),
    ("13", "Synthesis methods", "auto"),
    ("14", "Reporting bias assessment", "auto"),
    ("15", "Certainty assessment", "auto"),
    ("16", "Study selection", "auto"),
    ("17", "Study characteristics", "auto"),
    ("18", "Risk of bias in studies", "auto"),
    ("19", "Results of individual studies", "auto"),
    ("20", "Results of syntheses", "auto"),
    ("21", "Reporting biases", "auto"),
    ("22", "Certainty of evidence", "auto"),
    ("23", "Discussion", "person"),
    ("24", "Registration and protocol", "auto"),
    ("25", "Support", "person"),
    ("26", "Competing interests", "person"),
    ("27", "Availability of data, code and other materials", "auto"),
]


def write_report(ws: Workspace) -> dict:
    p, results = ws.protocol(require_lock=False), ws.read_json("results/results.json")
    if not results:
        raise WorkspaceError(f"Run the synthesis first: meta synthesize {ws.root}")
    conclusions = ws.read_json("results/conclusions.json")
    items, counts = studies(ws), flow_counts(ws, results)
    write_missing(ws)  # texts may have arrived since the last download
    tool, rob = load_instrument(p.rob_instrument), results["risk_of_bias"]
    folder = ws.path("results/figures")
    labels: dict[str, str] = {}
    for s in items:
        labels.setdefault(s["study_id"], s["label"])
    flow = plots.prisma(counts, folder)
    figures: dict[str, list[str]] = {}
    for o in results["outcomes"]:
        figures[o["id"]] = []
        if o["pooled"] and o["measure"] == "sens_spec":
            figures[o["id"]].append(plots.roc_plane(o, folder))
        elif o["pooled"]:
            figures[o["id"]].append(plots.forest(o, folder))
            if o["k_studies"] >= p.synthesis.min_studies_small_study_test:
                figures[o["id"]].append(plots.funnel(o, folder))
    ws.write_csv(
        "results/excluded_effects.csv",
        [{"outcome": o["id"], **r} for o in results["outcomes"] for r in o["not_pooled"]],
        ["outcome", "effect_id", "study_id", "label", "condition", "reason"],
    )
    blocking, advice = _checks(ws, results, counts, conclusions)
    c = conclusions or {}
    out = [f"# {p.title}\n", f"**Question.** {p.question}\n"]
    if blocking:
        out.append(
            f"> **Draft.** {len(blocking)} points remain before this review can be submitted. "
            "See [What remains](#what-remains).\n"
        )
    out += ["## Answer\n", c.get("answer") or "_The conclusions have not been written yet._", ""]
    out.append(
        _table(
            ["Outcome", "Result", "95% prediction interval", "Studies", "Certainty"],
            [
                [
                    o["name"],
                    _headline(o),
                    _interval((o["pooled"] or {}).get("pi")),
                    o["k_studies"],
                    _level(o),
                ]
                for o in results["outcomes"]
            ],
        )
    )
    out += [
        "## Methods\n",
        _methods(ws, p, tool),
        "## Results\n",
        "### Study selection\n",
        f"![PRISMA flow]({flow})\n",
    ]
    agree = screening_agreement(ws)
    out.append(
        f"Agreement between the two reviewers before adjudication: titles and abstracts, {_kappa(agree['abstract'])}; "
        f"full texts, {_kappa(agree['fulltext'])}; risk of bias answers, {_kappa(risk_agreement(ws))}.\n"
    )
    v = validate_against_human(ws)
    if v:
        lost = v["wrongly_excluded"]
        sens = (
            "not estimable"
            if v["estimated_sensitivity"] is None
            else f"{100 * v['estimated_sensitivity']:.0f}%"
        )
        out.append(
            f"Against a person, on {v['n']} records: {_kappa(v)}. The person would have kept {lost['x']} of the "
            f"{lost['n']} sampled records that the agents excluded. Estimated sensitivity: {sens}.\n"
        )
    out.append("### Characteristics of the studies\n")
    shown = [
        "design",
        "n_participants",
        "modality",
        "anatomical_site",
        "software",
        "discretisation_method",
        "ibsi_statement",
    ]
    fields = [f.name for f in p.extraction_fields][:4] + (shown if p.pipeline_fields else [])
    out.append(
        _table(
            ["Study", "Reference", *(f.replace("_", " ") for f in fields)],
            [
                [s["study_id"], s["label"], *(s["characteristics"].get(f) or "\u2013" for f in fields)]
                for s in items
            ],
        )
    )
    out.append(
        "A dash means that no value was extracted. It does not show that the paper omits it. "
        "All extracted fields are in `studies.csv`.\n"
    )
    ws.write_csv(
        "results/studies.csv",
        [
            {
                "study_id": s["study_id"],
                "record_id": s["record_id"],
                "reference": s["record"]["title"],
                "doi": s["record"]["doi"],
                **{f.name: s["characteristics"].get(f.name, "") for f in p.all_fields()},
            }
            for s in items
        ],
        None if items else ["study_id"],
    )
    out.append("### Risk of bias\n")
    if rob:
        out.append(f"![Risk of bias]({plots.risk_table(rob, tool, labels, folder)})\n")
        scored = [(k, r["metrics"]) for k, r in rob.items() if r.get("metrics")]
        if scored:
            out.append(
                _table(
                    ["Study", "METRICS score", "Category"],
                    [[k, f"{m['score']}%", m["category"]] for k, m in scored],
                )
            )
    else:
        out.append("_Not assessed yet._\n")
    out += [_outcome_section(o, conclusions, figures[o["id"]]) for o in results["outcomes"]]
    out.append("### Certainty of the evidence\n")
    out.append(
        _table(
            ["Outcome", "Domain", "Downgrade", "Reason", "Rated by"],
            [
                [o["name"], d, x["downgrade"], x["reason"], x["by"]]
                for o in results["outcomes"]
                for d, x in o["certainty"]["domains"].items()
            ],
        )
    )
    if any(c.get(k) for k in SECTIONS if k != "answer"):
        out.append("## Discussion\n")
        for title, key in (
            ("Differences between studies", "heterogeneity"),
            ("Limitations of the evidence", "limitations_evidence"),
            ("Limitations of this review", "limitations_review"),
            ("Implications for practice", "implications_practice"),
            ("Implications for research", "implications_research"),
        ):
            if c.get(key):
                out.append(f"### {title}\n\n{c[key]}\n")
    out.append("## What remains\n")
    out += [f"- [ ] {b}" for b in blocking] or [
        "Nothing blocks submission from the point of view of the program."
    ]
    if advice:
        out += ["\nWorth a look:\n", *(f"- {a}" for a in advice)]
    out.append("\n## Included studies\n")
    out += [
        f"- **{s['study_id']}** {s['record']['title']}. {s['label']}. "
        + (f"https://doi.org/{s['record']['doi']}" if s["record"]["doi"] else f"PMID {s['record']['pmid']}")
        for s in items
    ]
    ft = decisions(ws, "fulltext")
    gone = [r for r in load_records(ws) if ft.get(r.record_id, {}).get("decision") == "exclude"]
    out.append("\n## Reports excluded at full text\n")
    out.append(
        _table(
            ["Record", "Reference", "Criterion", "Reason"],
            [
                [
                    r.record_id,
                    f"{r.cite()}. {r.title}",
                    ft[r.record_id].get("criterion"),
                    ft[r.record_id].get("reason"),
                ]
                for r in gone
            ],
        )
    )
    out.append("## PRISMA 2020 checklist\n")
    out.append(
        _table(
            ["Item", "Topic", "Status"],
            [
                [n, t, "in this report" if k == "auto" else "to be written by the authors"]
                for n, t, k in PRISMA_ITEMS
            ],
        )
    )
    out.append(
        f"\nProduced by radiomics-crew {__version__} on {now()[:10]}. Data: `effects.csv`. Independent check in R: "
        "`check_in_R.R`.\n"
    )
    ws.path("results/report.md").write_text("\n".join(out), encoding="utf-8")
    ws.log("report", "written", blocking=len(blocking))
    return {"path": str(ws.path("results/report.md")), "blocking": blocking, "advice": advice}


def evidence_brief(ws: Workspace) -> str:
    """Short text for the expert panel, so that it argues from the review and not from memory."""
    results = ws.read_json("results/results.json")
    if not results:
        raise WorkspaceError(f"{ws.root} has no results yet: meta synthesize {ws.root}")
    p, labels = ws.protocol(require_lock=False), {}
    for s in studies(ws):
        ident = f"PMID {s['record']['pmid']}" if s["record"]["pmid"] else f"doi:{s['record']['doi']}"
        labels.setdefault(s["study_id"], f"{s['label']}, {ident}")
    lines = [f"Systematic review: {p.question} ({results['n_studies']} studies)."]
    for o in results["outcomes"]:
        reasons = "; ".join(
            f"{d}: {x['reason']}" for d, x in o["certainty"]["domains"].items() if x["downgrade"]
        )
        pi = (o["pooled"] or {}).get("pi")
        lines.append(
            f"- {o['name']}: {_headline(o)}"
            + (f"; 95% prediction interval {_interval(pi)}" if pi else "")
            + f". Certainty {o['certainty']['level']}"
            + (f" ({reasons})." if reasons else ".")
        )
        for m in o["moderators"]:
            if m["done"] and m["type"] == "category":
                g = "; ".join(
                    f"{x['level']} {fmt(x['estimate'])} ({_interval(x['ci'])})" for x in m["groups"]
                )
                lines.append(f"  by {m['moderator']}: {g}; p {_p(m['p'])}")
    lines.append("Studies: " + "; ".join(f"[{k}] {v}" for k, v in sorted(labels.items())))
    return "\n".join(lines)
