"""Agreement between reviewers, and between agents and people."""

from __future__ import annotations

from collections import Counter

from scipy.stats import binomtest


def cohen_kappa(a: list, b: list) -> dict:
    n = len(a)
    if n == 0:
        return {"n": 0, "agreement": None, "kappa": None}
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    ca, cb = Counter(a), Counter(b)
    expected = sum(ca[c] * cb[c] for c in ca) / n**2
    # Undefined when both reviewers gave everything the same label
    kappa = None if expected >= 1 else (observed - expected) / (1 - expected)
    return {"n": n, "agreement": observed, "kappa": kappa}


def share(x: int, n: int) -> dict:
    if n == 0:
        return {"x": x, "n": n, "value": None, "ci": None}
    ci = binomtest(x, n).proportion_ci(method="wilson")
    return {"x": x, "n": n, "value": x / n, "ci": [float(ci.low), float(ci.high)]}
