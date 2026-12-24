"""The arithmetic of the meta-analysis, checked against metafor (tests/reference) and against theory."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from radiomics_crew.meta.stats import models
from radiomics_crew.meta.stats.dta import fit_bivariate
from radiomics_crew.meta.stats.effects import NotComputable, back_transform, compute_effect, transform
from radiomics_crew.meta.stats.models import fit, leave_one_out, sign_test, small_study_test

REF = json.loads((Path(__file__).parent / "reference" / "metafor_reference.json").read_text())


def close(a, b, tol=1e-4):
    assert np.allclose(a, b, rtol=tol, atol=1e-6), f"{a} != {b}"


def test_two_level_model_matches_metafor():
    r = REF["twolevel"]
    f = fit(r["yi"], r["vi"])
    close(f.tau2, r["tau2"])
    close([f.beta[0], f.se[0], f.ci_low[0], f.ci_high[0]], [r["beta"], r["se"], r["lb"], r["ub"]])
    close(f.p[0], r["p"], 1e-3)
    close([f.i2, f.q, f.q_p], [r["I2"], r["QE"], r["QEp"]])
    close(f.tau2_ci, [r["tau2lb"], r["tau2ub"]], 1e-3)
    close(f.pi, [r["pilb"], r["piub"]])
    close(f.weights, r["w"])


def test_meta_regression_matches_metafor():
    d, r = REF["twolevel"], REF["metareg"]
    x = np.column_stack([np.ones(len(d["yi"])), r["mod"]])
    f = fit(d["yi"], d["vi"], x=x)
    close(f.tau2, r["tau2"])
    close(f.beta, r["beta"])
    close(f.se, r["se"])
    close([f.f_stat, f.f_p], [r["QM"], r["QMp"]])


@pytest.mark.parametrize("case", ["che", "che2"])
def test_multilevel_model_matches_metafor(case):
    r = REF[case]
    f = fit(r["yi"], r["vi"], r["study"], rho=0.6, smooth=False)
    close([f.tau2, f.omega2], r["sigma2"], 1e-3)
    close(f.beta[0], r["beta"])
    close(f.q, r["QE"])


def test_no_effect_gets_a_negative_weight():
    # Three correlated effects with very unequal variances, as extreme proportions have on the logit scale
    y, v, study = [1.1, 2.7, 2.7, 0.4], [0.57, 1.8, 1.8, 0.44], ["a", "a", "a", "b"]
    y, v, study = y + [2.2, 2.9], v + [1.2, 2.1], study + ["c", "c"]
    assert min(fit(y, v, study, smooth=False).weights) < 0
    assert min(fit(y, v, study).weights) > 0


def test_wald_interval_when_no_heterogeneity():
    f = fit([0.1, 0.11, 0.09, 0.1], [0.04, 0.05, 0.03, 0.06])
    close([f.tau2, f.se[0]], [0, REF["zero"]["se"]])
    assert math.isinf(f.df[0]) and "Wald" in f.method


def test_bivariate_model_matches_metafor():
    r = REF["dta"]
    f = fit_bivariate(r["tp"], r["fp"], r["fn"], r["tn"])
    close(f.mu, r["mu"], 1e-3)
    close(np.sqrt(np.diag(f.mu_cov)), r["se"], 1e-3)
    close(np.diag(f.sigma), r["tau2"], 1e-2)


def test_cr2_is_unbiased_under_the_working_model():
    """CR2 is defined by this property: its expectation equals the model-based variance."""
    study = np.array([1, 1, 1, 2, 2, 3, 4, 4, 5, 5, 5, 5, 6])
    rng = np.random.default_rng(0)
    vi = rng.uniform(0.01, 0.06, len(study))
    x = np.column_stack([np.ones(len(study)), rng.normal(size=len(study))])
    blocks = models._blocks(study)
    v_blocks = models._marginal([models._sampling_cov(vi, i, 0.6) for i in blocks], 0.05, 0.02)
    v = np.zeros((len(study),) * 2)
    for i, b in zip(blocks, v_blocks, strict=True):
        v[np.ix_(i, i)] = b
    # E[vcov] is linear in E[yy'] = V, so average the estimator over the columns of a square root of V
    total = np.zeros((2, 2))
    for column in np.linalg.cholesky(v).T:
        beta, m, inv, _ = models._gls(column, x, blocks, v_blocks)
        total += models._cr2(column, x, blocks, v_blocks, beta, m, inv)[0]
    close(total, m, 1e-8)


def test_cr2_degrees_of_freedom_in_the_balanced_case():
    """Equal clusters and an intercept: the robust t-test is the ordinary one on the cluster means."""
    study = np.repeat(np.arange(8), 3)
    y = np.random.default_rng(1).normal(size=24)
    f = fit(y, np.full(24, 0.05), study)
    means = y.reshape(8, 3).mean(axis=1)
    close(f.df[0], 7, 1e-6)
    close(f.se[0], means.std(ddof=1) / math.sqrt(8), 1e-6)


def test_robust_interval_covers_when_the_correlation_is_wrong():
    """True within-study correlation 0.95, assumed 0.2: coverage must stay near 95%."""
    rng = np.random.default_rng(3)
    study, hits, runs = np.repeat(np.arange(12), 4), 0, 150
    for _ in range(runs):
        shared, own = rng.normal(size=12), rng.normal(size=48)
        noise = 0.2 * (math.sqrt(0.95) * shared[study] + math.sqrt(0.05) * own)
        y = 0.5 + 0.15 * rng.normal(size=12)[study] + noise
        f = fit(y, np.full(48, 0.04), study, rho=0.2)
        hits += f.ci_low[0] < 0.5 < f.ci_high[0]
    assert 0.89 <= hits / runs <= 1


def test_effect_sizes_match_metafor():
    first = compute_effect("smd", {"value": 5.2, "sd": 1.1, "n": 20, "value2": 4.1, "sd2": 1.3, "n2": 22})
    close([first.yi, first.vi], [REF["smd"]["yi"][0], REF["smd"]["vi"][0]])
    rom = compute_effect(
        "ratio_of_means", {"value": 5.2, "sd": 1.1, "n": 20, "value2": 4.1, "sd2": 1.3, "n2": 22}
    )
    close([rom.yi, rom.vi], [REF["rom"]["yi"], REF["rom"]["vi"]])
    prop = compute_effect("proportion", {"events": 12, "total": 40})
    close([prop.yi, prop.vi], [REF["twolevel"]["yi"][0], REF["twolevel"]["vi"][0]])


def test_icc_variance_agrees_with_fisher_for_two_measurements():
    """With two measurements the ICC behaves like a correlation: var(z) is close to 1/(n - 3/2)."""
    e = compute_effect("icc", {"value": 0.8, "n": 200, "raters": 2})
    close(e.vi, 1 / 198.5, 0.02)


def test_icc_precision_grows_with_the_number_of_readers():
    two, five = (compute_effect("icc", {"value": 0.7, "n": 40, "raters": k}).vi for k in (2, 5))
    assert five < two


def test_ci_and_se_routes_agree():
    se = 0.02
    a = compute_effect("auc", {"value": 0.8, "se": se})
    b = compute_effect("auc", {"value": 0.8, "ci_low": 0.8 - 1.96 * se, "ci_high": 0.8 + 1.96 * se})
    close(a.vi, b.vi, 0.03)  # the delta method is a first-order approximation


def test_design_effect_shrinks_the_information_and_not_the_estimate():
    plain = compute_effect("proportion", {"events": 830, "total": 1000})
    correlated = compute_effect("proportion", {"events": 830, "total": 1000}, design_effect=10)
    close(plain.yi, correlated.yi)
    close(correlated.vi, 10 * plain.vi)


@pytest.mark.parametrize(
    "measure,data,why",
    [
        ("icc", {"value": 0.9}, "no confidence interval"),
        ("auc", {"value": 82, "n_pos": 20, "n_neg": 30}, "percentage"),
        ("auc", {"value": 0.8, "ci_low": 0.85, "ci_high": 0.9}, "outside its interval"),
        ("proportion", {"events": 12, "total": 10}, "impossible"),
        ("correlation", {"value": 1.0, "n": 30}, "no finite"),
        ("smd", {"value": 1.0, "n": 30}, "no confidence interval"),
    ],
)
def test_insufficient_or_impossible_data_are_refused(measure, data, why):
    with pytest.raises(NotComputable, match=why):
        compute_effect(measure, data)


@pytest.mark.parametrize("measure", ["icc", "auc", "proportion", "ratio", "mean"])
def test_transform_round_trip(measure):
    close(back_transform(measure, transform(measure, 0.73)), 0.73)


def test_small_study_test_finds_planted_asymmetry():
    rng = np.random.default_rng(5)
    n = rng.integers(20, 800, 40)
    y = 0.2 + 6 / np.sqrt(n) + rng.normal(size=40) / np.sqrt(n)
    f, predictor = small_study_test(y, 1 / n, np.arange(40), n=list(n))
    assert predictor == "1/sqrt(n)" and f.p[1] < 0.01


def test_leave_one_out_and_sign_test():
    r = REF["twolevel"]
    assert len(leave_one_out(r["yi"], r["vi"], list(range(8)))) == 8
    assert sign_test([1, 1, 1, 1, 1, 1, 0])["p"] == pytest.approx(2 * 0.5**6)
    assert sign_test([])["p"] is None


def test_models_the_data_cannot_support_are_refused():
    with pytest.raises(ValueError, match="cannot support"):
        fit([0.1], [0.1])
    with pytest.raises(ValueError, match="rank deficient"):
        fit([0.1, 0.2, 0.3], [0.1] * 3, x=np.ones((3, 2)))
    with pytest.raises(NotComputable, match="5 parameters"):
        fit_bivariate([5, 6], [1, 2], [2, 1], [9, 8])
