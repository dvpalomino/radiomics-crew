"""Random-effects meta-analysis, implemented once for the simple and the dependent case.

``fit`` covers three situations with one likelihood:

* one effect per study: the standard random-effects model, REML, with Hartung-Knapp-Sidik-Jonkman
  intervals under the conditions Cochrane recommends (more than two studies and tau2 > 0);
* several effects per study, the normal case in radiomics where a paper reports many features,
  readers or settings: a correlated and hierarchical effects model (Pustejovsky & Tipton 2022) with
  cluster-robust CR2 standard errors and Satterthwaite degrees of freedom, so that inference
  survives a wrong guess about the within-study correlation;
* either of them with moderators (subgroups, meta-regression).

Results are checked against the R package metafor in ``tests/test_meta_stats.py``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from scipy import optimize
from scipy.stats import chi2, f, norm, t


@dataclass
class Fit:
    beta: np.ndarray
    vcov: np.ndarray
    se: np.ndarray
    df: np.ndarray
    ci_low: np.ndarray
    ci_high: np.ndarray
    p: np.ndarray
    tau2: float  # between-study variance
    omega2: float  # within-study, between-effect variance (0 when each study has one effect)
    tau2_ci: tuple[float, float] | None
    i2: float
    q: float
    q_df: int
    q_p: float
    k_studies: int
    k_effects: int
    method: str
    names: list[str]
    pi: tuple[float, float] | None = None  # 95% prediction interval, intercept-only models
    f_stat: float | None = None
    f_df: tuple[float, float] | None = None
    f_p: float | None = None
    weights: np.ndarray | None = None  # % weight of each effect in the pooled mean
    notes: list[str] = field(default_factory=list)


def _blocks(study: np.ndarray) -> list[np.ndarray]:
    _, inverse = np.unique(study, return_inverse=True)
    return [np.flatnonzero(inverse == j) for j in range(inverse.max() + 1)]


def _sampling_cov(vi: np.ndarray, idx: np.ndarray, rho: float) -> np.ndarray:
    sd = np.sqrt(vi[idx])
    cov = rho * np.outer(sd, sd)
    np.fill_diagonal(cov, vi[idx])
    return cov


def _marginal(s_blocks: list[np.ndarray], tau2: float, omega2: float) -> list[np.ndarray]:
    return [s + tau2 + omega2 * np.eye(len(s)) for s in s_blocks]


def _gls(y, x, blocks, v_blocks):
    """Return beta, (X'WX)^-1, block inverses and log|V|."""
    p = x.shape[1]
    xtwx, xtwy, logdet, inverses = np.zeros((p, p)), np.zeros(p), 0.0, []
    for idx, v in zip(blocks, v_blocks, strict=True):
        w = np.linalg.inv(v)
        inverses.append(w)
        logdet += np.linalg.slogdet(v)[1]
        xtwx += x[idx].T @ w @ x[idx]
        xtwy += x[idx].T @ w @ y[idx]
    m = np.linalg.inv(xtwx)
    return m @ xtwy, m, inverses, logdet


def _reml_nll(y, x, blocks, v_blocks) -> float:
    beta, m, inverses, logdet = _gls(y, x, blocks, v_blocks)
    resid = y - x @ beta
    rss = sum(resid[i] @ w @ resid[i] for i, w in zip(blocks, inverses, strict=True))
    return 0.5 * (logdet - np.linalg.slogdet(m)[1] + rss)


def _estimate_variances(y, x, blocks, s_blocks, multilevel: bool, scale: float) -> tuple[float, float]:
    """REML over the variance components, on a scale-free grid first so a local optimum is not missed."""

    def nll(theta) -> float:
        tau2, omega2 = theta if multilevel else (theta[0], 0.0)
        return _reml_nll(y, x, blocks, _marginal(s_blocks, tau2 * scale, omega2 * scale))

    grid = [0.0, 0.01, 0.05, 0.2, 0.5, 1.0, 2.0, 5.0, 20.0]
    starts = [(a, b) for a in grid for b in grid] if multilevel else [(a,) for a in grid]
    best = min(starts, key=nll)
    if not multilevel:
        i = grid.index(best[0])
        lo, hi = grid[max(i - 1, 0)], grid[i + 1] if i + 1 < len(grid) else 1e4
        res = optimize.minimize_scalar(
            lambda a: nll((a,)), bounds=(lo, hi), method="bounded", options={"xatol": 1e-10}
        )
        a = float(res.x) if res.fun < nll((0.0,)) - 1e-12 else 0.0
        return a * scale, 0.0
    bounds = [(0.0, None)] * 2
    x0 = np.array(best)
    for _ in range(2):  # a second pass polishes the first from its own optimum
        res = optimize.minimize(
            nll,
            x0,
            method="Nelder-Mead",
            bounds=bounds,
            options={"xatol": 1e-9, "fatol": 1e-12, "maxiter": 4000},
        )
        x0 = res.x
    a, b = (0.0 if v < 1e-8 else float(v) for v in res.x)
    return a * scale, b * scale


def _q_profile(y, x, blocks, vi, level: float) -> tuple[float, float] | None:
    """Q-profile interval for tau2 (Viechtbauer 2007). One effect per study only."""
    df = len(y) - x.shape[1]
    if df < 1:
        return None

    def q_gen(tau2: float) -> float:
        w = 1 / (vi + tau2)
        beta = np.linalg.solve((x * w[:, None]).T @ x, (x * w[:, None]).T @ y)
        return float(np.sum(w * (y - x @ beta) ** 2))

    alpha = 1 - level
    limits = []
    for target in (chi2.ppf(1 - alpha / 2, df), chi2.ppf(alpha / 2, df)):
        if q_gen(0.0) <= target:
            limits.append(0.0)
            continue
        hi = max(float(np.mean(vi)), 1e-12)
        while q_gen(hi) > target:
            hi *= 2
            if hi > 1e12:
                return None
        limits.append(float(optimize.brentq(lambda a, goal=target: q_gen(a) - goal, 0.0, hi, xtol=1e-14)))
    return limits[0], limits[1]


def _inv_sqrt(a: np.ndarray) -> np.ndarray:
    """Symmetric Moore-Penrose inverse square root."""
    val, vec = np.linalg.eigh((a + a.T) / 2)
    keep = val > max(val.max(), 0) * 1e-10
    return (vec[:, keep] / np.sqrt(val[keep])) @ vec[:, keep].T


def _cr2(y, x, blocks, v_blocks, beta, m, inverses):
    """CR2 covariance and the pieces needed for Satterthwaite degrees of freedom.

    Returns the covariance and a function mapping a contrast vector to its degrees of freedom.
    """
    n, p = x.shape
    resid = y - x @ beta
    v = np.zeros((n, n))
    for idx, vb in zip(blocks, v_blocks, strict=True):
        v[np.ix_(idx, idx)] = vb
    xw = np.zeros((p, n))
    for idx, w in zip(blocks, inverses, strict=True):
        xw[:, idx] = x[idx].T @ w
    resid_maker = np.eye(n) - x @ m @ xw
    meat, adjusted = np.zeros((p, p)), []
    for idx, vb, w in zip(blocks, v_blocks, inverses, strict=True):
        d = np.linalg.cholesky(vb).T  # vb = d' d
        # Under the working model, Var(resid_j) = V_j - X_j M X_j'
        b = d @ (vb - x[idx] @ m @ x[idx].T) @ d.T
        a = d.T @ _inv_sqrt(b) @ d
        g = x[idx].T @ w @ a  # p x n_j
        score = g @ resid[idx]
        meat += np.outer(score, score)
        adjusted.append(m @ g @ resid_maker[idx])  # p x n
    vcov = m @ meat @ m

    def dof(c: np.ndarray) -> float:
        rows = np.array([c @ a for a in adjusted])  # J x n
        s = rows @ v @ rows.T
        return float(np.trace(s) ** 2 / np.sum(s**2))

    return vcov, dof


def fit(
    yi,
    vi,
    study=None,
    x=None,
    names: list[str] | None = None,
    *,
    rho: float = 0.6,
    smooth: bool = True,
    level: float = 0.95,
    ci_method: str = "hksj",
    test_terms: list[int] | None = None,
) -> Fit:
    """Fit a random-effects model.

    ``study`` identifies the independent unit. ``rho`` is the assumed correlation between sampling
    errors of effects from the same study. ``test_terms`` lists the columns of ``x`` tested jointly.

    ``smooth`` replaces the sampling variances inside each study by their average. Correlated effects
    with unequal variances can otherwise get negative weights, so that a higher result in one study
    lowers the pooled value. The robust variance protects the inference from this approximation.
    """
    y, v = np.asarray(yi, float), np.asarray(vi, float)
    n = len(y)
    study = np.arange(n) if study is None else np.asarray(study)
    x = np.ones((n, 1)) if x is None else np.asarray(x, float)
    names = names or (["intercept"] if x.shape[1] == 1 else [f"x{i}" for i in range(x.shape[1])])
    p = x.shape[1]
    if n == 0 or len(v) != n or len(study) != n:
        raise ValueError("yi, vi and study must be non-empty and of equal length")
    if not (np.all(np.isfinite(y)) and np.all(np.isfinite(v)) and np.all(v > 0)):
        raise ValueError("effects must be finite and variances positive")
    if np.linalg.matrix_rank(x) < p:
        raise ValueError("design matrix is rank deficient: a moderator is constant or redundant")

    blocks = _blocks(study)
    k = len(blocks)
    if k <= p:
        raise ValueError(f"{k} studies cannot support a model with {p} coefficients")
    multilevel = n > k
    if smooth and multilevel:
        v = v.copy()
        for idx in blocks:
            v[idx] = v[idx].mean()
    s_blocks = [_sampling_cov(v, idx, rho) for idx in blocks]
    scale = max(float(np.var(y)), float(np.median(v)), 1e-12)
    tau2, omega2 = _estimate_variances(y, x, blocks, s_blocks, multilevel, scale)
    v_blocks = _marginal(s_blocks, tau2, omega2)
    beta, m, inverses, _ = _gls(y, x, blocks, v_blocks)
    notes: list[str] = []

    # Cochran's Q and I2 under the fixed-effect weights
    b0, m0, inv0, _ = _gls(y, x, blocks, s_blocks)
    r0 = y - x @ b0
    q = float(sum(r0[i] @ w @ r0[i] for i, w in zip(blocks, inv0, strict=True)))
    q_df = n - p
    trace_p = sum(np.trace(w) for w in inv0) - np.trace(
        m0 @ sum(x[i].T @ w @ w @ x[i] for i, w in zip(blocks, inv0, strict=True))
    )
    typical = q_df / trace_p if trace_p > 0 else float(np.mean(v))
    i2 = 100 * (tau2 + omega2) / (tau2 + omega2 + typical)

    tests = test_terms if test_terms is not None else (list(range(1, p)) if p > 1 else None)
    f_stat = f_df = f_p = None
    if multilevel:
        vcov, dof = _cr2(y, x, blocks, v_blocks, beta, m, inverses)
        df = np.array([dof(e) for e in np.eye(p)])
        method = "Correlated and hierarchical effects, REML, CR2 robust variance"
        if df.min() < 4:
            notes.append("fewer than 4 effective degrees of freedom: robust p-values are unreliable")
        if tests:
            c = np.eye(p)[tests]
            stat = float(beta[tests] @ np.linalg.solve(c @ vcov @ c.T, beta[tests]))
            r = len(tests)
            # Conservative joint test: Hotelling-type scaling with the smallest coefficient df
            eta = max(float(df[tests].min()), 0.5)
            if eta - r + 1 > 0:
                f_stat = stat * (eta - r + 1) / (eta * r)
                f_df = (float(r), eta - r + 1)
                f_p = float(f.sf(f_stat, *f_df))
            else:
                notes.append("too few studies for a joint test of the moderator")
    else:
        df = np.full(p, float(k - p))
        w = 1 / (v + tau2)
        q_scale = float(np.sum(w * (y - x @ beta) ** 2) / (k - p))
        use_hksj = ci_method == "hksj" and k > 2 and tau2 > 0
        if use_hksj:
            vcov, method = m * q_scale, "Random effects, REML, Hartung-Knapp-Sidik-Jonkman"
        else:
            vcov, df = m, np.full(p, np.inf)
            method = "Random effects, REML, Wald-type"
            if ci_method == "hksj":
                notes.append("Wald-type interval used because k = 2 or the estimated tau2 is 0")
        if tests:
            c = np.eye(p)[tests]
            stat = float(beta[tests] @ np.linalg.solve(c @ vcov @ c.T, beta[tests]))
            r = len(tests)
            if use_hksj:
                f_stat, f_df = stat / r, (float(r), float(k - p))
                f_p = float(f.sf(f_stat, *f_df))
            else:
                f_stat, f_df, f_p = stat / r, (float(r), math.inf), float(chi2.sf(stat, r))

    se = np.sqrt(np.diag(vcov))
    a = 1 - (1 - level) / 2
    crit = np.array([norm.ppf(a) if math.isinf(d) else t.ppf(a, d) for d in df])
    with np.errstate(divide="ignore", invalid="ignore"):
        stat = np.abs(beta / se)
    pvals = np.array(
        [2 * (norm.sf(s) if math.isinf(d) else t.sf(s, d)) for s, d in zip(stat, df, strict=True)]
    )

    pi = weights = None
    if p == 1 and np.allclose(x, 1):
        if k >= 3:
            half = crit[0] * math.sqrt(tau2 + omega2 + se[0] ** 2)
            pi = (float(beta[0] - half), float(beta[0] + half))
        raw = np.zeros(n)
        for idx, w in zip(blocks, inverses, strict=True):
            raw[idx] = w.sum(axis=0)
        weights = 100 * raw / raw.sum()

    return Fit(
        beta=beta,
        vcov=vcov,
        se=se,
        df=df,
        ci_low=beta - crit * se,
        ci_high=beta + crit * se,
        p=pvals,
        tau2=tau2,
        omega2=omega2,
        tau2_ci=None if multilevel else _q_profile(y, x, blocks, v, level),
        i2=i2,
        q=q,
        q_df=q_df,
        q_p=float(chi2.sf(q, q_df)) if q_df > 0 else 1.0,
        k_studies=k,
        k_effects=n,
        method=method,
        names=names,
        pi=pi,
        f_stat=f_stat,
        f_df=f_df,
        f_p=f_p,
        weights=weights,
        notes=notes,
    )


def leave_one_out(yi, vi, study, **kw) -> list[dict]:
    """Refit without each study in turn."""
    y, v, s = np.asarray(yi, float), np.asarray(vi, float), np.asarray(study)
    rows = []
    for name in dict.fromkeys(s.tolist()):
        keep = s != name
        if len(set(s[keep].tolist())) < 2:
            continue
        r = fit(y[keep], v[keep], s[keep], **kw)
        rows.append(
            {
                "omitted": name,
                "estimate": float(r.beta[0]),
                "ci_low": float(r.ci_low[0]),
                "ci_high": float(r.ci_high[0]),
                "tau2": r.tau2,
                "i2": r.i2,
            }
        )
    return rows


def small_study_test(yi, vi, study, n=None, **kw) -> tuple[Fit, str]:
    """Regression test for funnel asymmetry.

    With sample sizes the predictor is 1/sqrt(n), because the standard error of a logit or an AUC is
    a function of the estimate itself and produces asymmetry even without any reporting bias.
    """
    v = np.asarray(vi, float)
    if n is not None and all(a is not None and a > 0 for a in n):
        predictor, label = 1 / np.sqrt(np.asarray(n, float)), "1/sqrt(n)"
    else:
        predictor, label = np.sqrt(v), "standard error"
    x = np.column_stack([np.ones(len(v)), predictor])
    return fit(yi, v, study, x, ["intercept", label], **kw), label


def sign_test(directions: list[int]) -> dict:
    """Vote counting on direction of effect, the only defensible kind (Cochrane Handbook, ch. 12)."""
    from scipy.stats import binomtest

    up, down = sum(d > 0 for d in directions), sum(d < 0 for d in directions)
    n = up + down
    if n == 0:
        return {"favour_first": 0, "favour_second": 0, "p": None, "proportion": None, "ci": None}
    test = binomtest(up, n, 0.5)
    ci = test.proportion_ci(method="wilson")
    return {
        "favour_first": up,
        "favour_second": down,
        "p": float(test.pvalue),
        "proportion": up / n,
        "ci": [float(ci.low), float(ci.high)],
    }
