"""The whole pipeline, from search to report, with scripted reviewers and known answers."""

from __future__ import annotations

import json
import math

import pytest

from radiomics_crew.meta.conclusions import unsupported, write_conclusions
from radiomics_crew.meta.extraction import run_extraction, studies
from radiomics_crew.meta.report import evidence_brief, flow_counts, write_report
from radiomics_crew.meta.risk import run_risk
from radiomics_crew.meta.screening import (
    draw_sample,
    get_fulltexts,
    included,
    screen_abstracts,
    screen_fulltexts,
    validate_against_human,
)
from radiomics_crew.meta.search import load_records, recall_check, run_search
from radiomics_crew.meta.synthesis import run_synthesis
from radiomics_crew.meta.workspace import WorkspaceError


def advance(ws, script, until="report"):
    steps = {
        "search": lambda: run_search(ws),
        "screen": lambda: screen_abstracts(ws, script),
        "fulltext": lambda: (get_fulltexts(ws), screen_fulltexts(ws, script)),
        "extract": lambda: (run_extraction(ws, script), run_risk(ws, script)),
        "synthesize": lambda: run_synthesis(ws),
        "conclude": lambda: write_conclusions(ws, script),
        "report": lambda: write_report(ws),
    }
    out = None
    for name, step in steps.items():
        out = step()
        if name == until:
            return out


def test_full_run_produces_the_planted_answer(review, script):
    info = advance(review, script)
    results = review.read_json("results/results.json")
    icc = next(o for o in results["outcomes"] if o["id"] == "icc")
    assert icc["k_studies"] == 6 and len(icc["effects"]) == 12
    assert 0.80 < icc["pooled"]["estimate"] < 0.92
    assert icc["pooled"]["ci"][0] < icc["pooled"]["estimate"] < icc["pooled"]["ci"][1]
    # Study 2: the adjudicated 0.79 is used, neither reviewer's misreading
    assert any(math.isclose(math.tanh(r["yi"]), 0.79, abs_tol=1e-6) for r in icc["effects"])
    report = review.path("results/report.md").read_text()
    for heading in (
        "## Answer",
        "### Search",
        "### Risk of bias",
        "### Certainty of the evidence",
        "## What remains",
    ):
        assert heading in report
    assert review.path("results/figures/prisma_flow.png").exists()
    assert review.path("results/figures/forest_icc.svg").exists()
    assert any("person" in b.lower() for b in info["blocking"])


def test_invented_number_never_reaches_the_analysis(review, script):
    advance(review, script, "synthesize")
    icc = review.read_json("results/results.json")["outcomes"][0]
    assert all(r["feature"] != "GLSZM" for r in icc["effects"])
    assert any(r["feature"] == "GLSZM" and "quote not found" in r["reason"] for r in icc["not_pooled"])


def test_flow_counts_add_up(review, script):
    advance(review, script, "synthesize")
    c = flow_counts(review, review.read_json("results/results.json"))
    assert c["identified"] == 9 and c["duplicates"] == 1 and c["auto_excluded"] == 1
    assert c["identified"] - c["duplicates"] - c["auto_excluded"] == c["screened"] == 7
    assert c["screened"] - c["excluded_abstract"] == c["sought"] == 6
    assert c["assessed"] == c["sought"] - c["not_retrieved"] == c["reports"] == c["studies"] == 6


def test_disagreement_is_adjudicated_and_recorded(review, script):
    advance(review, script, "screen")
    rows = [r for r in review.rows("screening.jsonl") if r["by"] == "adjudicator"]
    assert len(rows) == 1 and rows[0]["vote_a"]["decision"] != rows[0]["vote_b"]["decision"]


def test_finished_work_is_not_repeated(review, script):
    advance(review, script, "extract")
    before = len(script.calls)
    screen_abstracts(review, script)
    screen_fulltexts(review, script)
    run_extraction(review, script)
    run_risk(review, script)
    assert len(script.calls) == before


def test_interrupted_write_is_redone(review, script):
    advance(review, script, "extract")
    path = review.path("extraction.jsonl")
    text = path.read_text().rstrip("\n")
    path.write_text(text[: len(text) - 40])
    assert len(review.rows("extraction.jsonl")) == 5
    run_extraction(review, script)
    assert all(s["extracted"] for s in studies(review))


def test_locked_protocol_cannot_change_silently(review, script):
    path = review.path("protocol.yaml")
    path.write_text(path.read_text().replace("Test-retest CT}", "Test-retest CT or MRI}"))
    with pytest.raises(WorkspaceError, match="changed after it was locked"):
        run_search(review)
    with pytest.raises(WorkspaceError, match="needs a --reason"):
        review.lock()
    review.lock("MRI added at the request of a coauthor")
    assert review.lock_info()["amendments"][0]["stage"] == "before search"
    run_search(review)


def test_recall_against_known_studies(review, script):
    advance(review, script, "search")
    assert recall_check(review) == {"known": 2, "found": 1, "missing": ["10.1000/absent"]}


def test_human_decisions_win(review, script):
    advance(review, script, "extract")
    first = included(review)[0].record_id
    with review.path("human/screening.csv").open("a") as fh:
        fh.write(f"{first},fulltext,exclude,E1,wrong population,DP\n")
    assert first not in {r.record_id for r in included(review)}
    invented = next(e for s in studies(review) for e in s["effects"] if e["check"] != "verified") if any(
        e["check"] != "verified" for s in studies(review) for e in s["effects"]) else None  # fmt: skip
    assert invented is None  # study 1 carried it and is now out
    target = studies(review)[0]["effects"][0]["effect_id"]
    with review.path("human/extraction.csv").open("a") as fh:
        fh.write(f"{target},set,value,0.5,misread,DP\n")
    fixed = next(e for s in studies(review) for e in s["effects"] if e["effect_id"] == target)
    assert fixed["value"] == 0.5 and fixed["check"] == "corrected by a person"


def test_semicolon_csv_from_spanish_excel(review, script):
    advance(review, script, "screen")
    rid = load_records(review)[0].record_id
    review.path("human/screening.csv").write_text(
        f"\ufeffrecord_id;stage;decision;criterion;reason;reviewer\n{rid};abstract;exclude;E1;x;DP\n",
        encoding="utf-8",
    )
    assert flow_counts(review)["excluded_abstract"] == 2


def test_human_certainty_override_lifts_the_provisional_flag(review, script):
    review.path("human/certainty.csv").write_text(
        "outcome_id,domain,downgrade,reason,reviewer\nicc,indirectness,1,phantoms only,DP\n"
    )
    advance(review, script, "synthesize")
    icc, robust = review.read_json("results/results.json")["outcomes"]
    assert not icc["certainty"]["provisional"] and robust["certainty"]["provisional"]
    assert icc["certainty"]["domains"]["indirectness"]["by"] == "DP"


def test_moderators_and_sensitivity_analyses(review, script):
    advance(review, script, "synthesize")
    icc, robust = review.read_json("results/results.json")["outcomes"]
    by = {m["moderator"]: m for m in icc["moderators"]}
    assert by["modality"]["done"] and by["n_participants"]["done"]
    family = {g["level"]: g["estimate"] for g in by["feature_family"]["groups"]}
    assert family["first-order"] > family["glcm"]
    names = {s["analysis"] for s in icc["sensitivity_analyses"]}
    assert "Without studies at high risk of bias" in names
    assert "Studies that share a public dataset treated as one" in names  # RIDER appears twice
    assert {"Design effect 1", "Design effect 30"} <= {s["analysis"] for s in robust["sensitivity_analyses"]}


def test_too_few_studies_are_described_and_not_pooled(review, script):
    path = review.path("protocol.yaml")
    path.write_text(path.read_text().replace("synthesis:\n", "synthesis:\n  min_studies: 20\n"))
    review.lock("test")
    advance(review, script)
    icc = review.read_json("results/results.json")["outcomes"][0]
    assert icc["pooled"] is None and icc["unpooled"]["median"] > 0.7
    assert "No meta-analysis" in review.path("results/report.md").read_text()


def test_unsupported_sentences_are_removed_from_the_conclusions(review, script):
    out = advance(review, script, "conclude")
    assert out["answer"] == "Texture features are probably repeatable [S001]."
    assert out["heterogeneity"] == ""
    assert len(out["removed_sentences"]) == 2


def test_number_guard():
    allowed = {0.853, 6.0, 0.41}
    assert unsupported("The ICC was 0.85 in 6 studies, or 85%.", allowed, set()) == []
    assert unsupported("The 95% interval in PyRadiomics3 and IBSI-2.", allowed, set()) == []
    assert unsupported("The ICC was 0.87.", allowed, set()) == ["0.87"]
    assert unsupported("There were 7 studies.", allowed, set()) == ["7"]
    assert unsupported("As in [S004].", allowed, {"S001"}) == ["S004"]


def test_validation_against_a_person(review, script):
    advance(review, script, "screen")
    draw_sample(review, 10)
    path = review.path("human/validation_sample.csv")
    lines = path.read_text().splitlines()
    path.write_text(
        "\n".join([lines[0], *(line[: line.rindex(",,")] + ",include," for line in lines[1:])]) + "\n"
    )
    v = validate_against_human(review)
    # The person keeps the one record that the agents dropped, out of seven that were eligible
    assert v["n"] == 7 and v["wrongly_excluded"]["x"] == 1
    assert v["estimated_sensitivity"] == pytest.approx(6 / 7)


def test_failed_database_is_reported(review, script, monkeypatch):
    from radiomics_crew.meta import search
    from radiomics_crew.meta.http import SourceError

    def broken(query, spec, cap):
        raise SourceError("HTTP 500 api_key=SECRET")

    monkeypatch.setitem(search.CLIENTS, "arxiv", broken)
    row = run_search(review, ["pubmed", "arxiv"])[1]
    assert row["status"] == "failed" and "SECRET" not in json.dumps(row)
    advance(review, script)
    assert "The search in arxiv failed" in review.path("results/report.md").read_text()


def test_systematic_failure_stops_the_run(review, script, monkeypatch):
    advance(review, script, "fulltext")

    def boom(*_):
        raise RuntimeError("invalid api key")

    monkeypatch.setattr(script, "extract_study", boom)
    with pytest.raises(WorkspaceError, match="invalid api key"):
        run_extraction(review, script)


def test_report_describes_the_readings_that_took_place(review, script):
    advance(review, script)
    report = review.path("results/report.md").read_text()
    assert "Two language-model reviewers" in report and "There was one reader" not in report

    for name in ("screening.jsonl", "extraction.jsonl", "risk_of_bias.jsonl"):
        rows = review.rows(name)
        for r in rows:
            if name == "screening.jsonl":
                r |= {"vote_b": None, "by": "single reader"}
            elif name == "extraction.jsonl":
                r["agreement"] = None
            else:
                r["answers"] = [{**x, "b": None} for x in r["answers"]]
        review.rewrite(name, rows)
    write_report(review)
    report = review.path("results/report.md").read_text()
    assert "Two language-model reviewers" not in report and "There was one reader" in report
    assert "risk of bias answers, not available" in report


def test_missing_list_follows_the_texts_that_arrive(review, script):
    advance(review, script)
    first = included(review)[0].record_id
    review.append("fulltext/status.jsonl", {"record_id": first, "status": "not retrieved", "detail": "x"})
    write_report(review)
    assert first not in review.path("fulltext/missing.csv").read_text()  # it was read and assessed


def test_linked_reports_count_as_one_study(review, script):
    advance(review, script, "extract")
    a, b = (r.record_id for r in included(review)[:2])
    with review.path("human/study_links.csv").open("a") as fh:
        fh.write(f"{b},{a},same cohort,DP\n")
    run_synthesis(review)
    assert review.read_json("results/results.json")["outcomes"][0]["k_studies"] == 5


def test_panel_brief_carries_estimates_and_sources(review, script):
    advance(review, script, "synthesize")
    brief = evidence_brief(review)
    assert "95% CI" in brief and "doi:10.1000/s1" in brief and "Certainty" in brief


def _study(i, effects, **chars):
    return {
        "study_id": f"S{i:03d}", "record_id": f"R{i:05d}", "label": f"Author{i} 2020", "characteristics": chars,
        "record": {"preprint": False},
        "effects": [{"effect_id": f"R{i:05d}-E{j:02d}", "check": "verified", "check_detail": "", "condition": "",
                     "ibsi": {"family": "", "code": ""}, **e} for j, e in enumerate(effects, 1)],
    }  # fmt: skip


def _outcome(review, **spec):
    from radiomics_crew.meta.protocol import Outcome

    protocol = review.protocol()
    outcome = Outcome(name="Test", definition="d", primary=True, **spec)
    return protocol.model_copy(update={"outcomes": [outcome]}), outcome


def test_accuracy_outcome_prefers_external_data_and_draws_the_roc_plane(review, tmp_path):
    from radiomics_crew.meta import plots
    from radiomics_crew.meta.certainty import rate
    from radiomics_crew.meta.synthesis import analyse_outcome

    p, outcome = _outcome(review, id="acc", measure="sens_spec")
    tables = [
        (40, 10, 8, 50),
        (35, 12, 12, 60),
        (55, 9, 15, 70),
        (28, 20, 5, 45),
        (60, 15, 20, 90),
        (22, 4, 9, 38),
    ]
    items = []
    for i, (tp, fp, fn, tn) in enumerate(tables, 1):
        cell = {"outcome_id": "acc", "tp": tp, "fp": fp, "fn": fn, "tn": tn, "split": "external test"}
        items.append(
            _study(
                i,
                [
                    {**cell, "split": "training", "fn": 1},
                    {**cell, "split": "cross-validation", "fn": 2},
                    cell,
                ],
            )
        )
    o = analyse_outcome(p, items, outcome, {})
    assert [r["effect_id"][-3:] for r in o["effects"]] == ["E03"] * 6
    assert 0.7 < o["pooled"]["sensitivity"] < 0.85 and 0.75 < o["pooled"]["specificity"] < 0.9
    assert rate(o, outcome, {}, [])["level"] in {"low", "moderate"}
    assert (tmp_path / plots.roc_plane(o, tmp_path / "figures")).exists()


def test_paired_auc_difference_with_funnel(review, tmp_path):
    from radiomics_crew.meta import plots
    from radiomics_crew.meta.synthesis import analyse_outcome

    p, outcome = _outcome(review, id="gain", measure="auc_difference", null_value=0)
    items = [
        _study(i, [{"outcome_id": "gain", "value": 0.80 + 0.003 * i, "value2": 0.76, "n_pos": 20 * i, "n_neg": 30 * i,
                    "split": "external test"}])
        for i in range(1, 13)
    ]  # fmt: skip
    o = analyse_outcome(p, items, outcome, {})
    assert o["pooled"]["ci"][0] > 0 and o["small_study"]["predictor"] == "1/sqrt(n)"
    assert {s["analysis"] for s in o["sensitivity_analyses"]} >= {"Correlation between paired AUCs 0"}
    for draw in (plots.funnel, plots.forest):
        assert (tmp_path / draw(o, tmp_path / "figures")).exists()
