"""Bivariate random-effects model for sensitivity and specificity (Reitsma et al. 2005).

Sensitivity and specificity trade off through the threshold, so pooling each one separately, or
pooling accuracy, is wrong. The model is the normal approximation on the logits, fitted by REML.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import optimize
from scipy.stats import norm

from .effects import NotComputable, expit


@dataclass
class DTAFit:
    sensitivity: tuple[float, float, float]
    specificity: tuple[float, float, float]
    mu: np.ndarray  # logit sensitivity, logit specificity
    mu_cov: np.ndarray
    sigma: np.ndarray  # between-study covariance
    k: int
    lr_positive: float
    lr_negative: float
    diagnostic_or: float
    corrected: int  # number of studies given a continuity correction
    converged: bool


def logits(tp, fp, fn, tn):
    """Logit sensitivity and specificity with variances. Corrects only studies with an empty cell."""
    cells = np.column_stack([np.asarray(a, float) for a in (tp, fp, fn, tn)])
    if np.any(cells < 0) or np.any(cells[:, 0] + cells[:, 2] == 0) or np.any(cells[:, 1] + cells[:, 3] == 0):
        raise NotComputable("each study needs at least one case with and one without the condition")
    zero = (cells == 0).any(axis=1)
    cells[zero] += 0.5
    tp, fp, fn, tn = cells.T
    y = np.column_stack([np.log(tp / fn), np.log(tn / fp)])
    s = np.column_stack([1 / tp + 1 / fn, 1 / tn + 1 / fp])
    return y, s, int(zero.sum())


def _solve(theta, y, s):
    a, b, c = theta
    chol = np.array([[np.exp(a), 0.0], [b, np.exp(c)]])
    sigma = chol @ chol.T
    prec, wy, logdet, rss = np.zeros((2, 2)), np.zeros(2), 0.0, 0.0
    inverses = []
    for yi, si in zip(y, s, strict=True):
        v = sigma + np.diag(si)
        w = np.linalg.inv(v)
        inverses.append(w)
        prec += w
        wy += w @ yi
        logdet += np.linalg.slogdet(v)[1]
    cov = np.linalg.inv(prec)
    mu = cov @ wy
    for yi, w in zip(y, inverses, strict=True):
        rss += (yi - mu) @ w @ (yi - mu)
    nll = 0.5 * (logdet + np.linalg.slogdet(prec)[1] + rss)
    return nll, mu, cov, sigma


def fit_bivariate(tp, fp, fn, tn, level: float = 0.95) -> DTAFit:
    y, s, corrected = logits(tp, fp, fn, tn)
    k = len(y)
    if k < 4:
        raise NotComputable(f"the bivariate model has 5 parameters; {k} studies cannot support it")
    spread = np.log(np.clip(np.std(y, axis=0), 0.05, None))
    results = [
        optimize.minimize(
            lambda th: _solve(th, y, s)[0],
            start,
            method="L-BFGS-B",
            bounds=[(-12, 5), (-20, 20), (-12, 5)],
            options={"maxiter": 2000, "ftol": 1e-14, "gtol": 1e-9},
        )
        for start in ([spread[0], 0, spread[1]], [spread[0], -0.3, spread[1]], [-2, 0.1, -2])
    ]
    best = min(results, key=lambda r: r.fun)
    _, mu, cov, sigma = _solve(best.x, y, s)
    crit = norm.ppf(0.5 + level / 2)
    se = np.sqrt(np.diag(cov))
    sens, spec = ((expit(mu[i]), expit(mu[i] - crit * se[i]), expit(mu[i] + crit * se[i])) for i in range(2))
    return DTAFit(
        sensitivity=sens,
        specificity=spec,
        mu=mu,
        mu_cov=cov,
        sigma=sigma,
        k=k,
        lr_positive=sens[0] / (1 - spec[0]),
        lr_negative=(1 - sens[0]) / spec[0],
        diagnostic_or=float(np.exp(mu.sum())),
        corrected=corrected,
        converged=bool(best.success),
    )
