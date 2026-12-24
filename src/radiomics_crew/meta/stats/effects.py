"""Turn what a paper reports into an effect size and a sampling variance.

Every function is pure arithmetic: no model is asked to compute anything. Where the paper does
not report enough to derive a variance, ``NotComputable`` says exactly what is missing, and that
reason travels to the report. A variance is never imputed silently.

Analysis scales
    icc, ccc, correlation   Fisher's z
    proportion, auc         logit
    ratio (HR, OR, RR)      log
    ratio_of_means          log
    auc_difference, mean, mean_difference, smd    natural scale
    sens_spec               handled by ``stats.dta`` (bivariate), not here
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from scipy.stats import norm

MEASURES = {
    "icc": "Intraclass correlation coefficient",
    "ccc": "Lin's concordance correlation coefficient",
    "correlation": "Correlation coefficient (Pearson or Spearman)",
    "proportion": "Proportion",
    "auc": "Area under the ROC curve",
    "auc_difference": "Difference in AUC (first arm minus second arm)",
    "ratio": "Hazard, odds or risk ratio",
    "ratio_of_means": "Ratio of means (first arm over second arm)",
    "mean": "Mean",
    "mean_difference": "Mean difference (first arm minus second arm)",
    "smd": "Standardised mean difference (Hedges' g)",
    "sens_spec": "Sensitivity and specificity",
}

_BOUNDED = {"icc": (-1, 1), "ccc": (-1, 1), "correlation": (-1, 1), "proportion": (0, 1), "auc": (0, 1)}
_EPS = 1e-9


class NotComputable(ValueError):
    """The reported data do not determine an effect size with a sampling variance."""


@dataclass
class Effect:
    yi: float
    vi: float
    method: str
    n: float | None = None  # precision proxy that does not depend on yi, used by the Egger test
    warnings: list[str] = field(default_factory=list)

    @property
    def sei(self) -> float:
        return math.sqrt(self.vi)


def fisher_z(r: float) -> float:
    return math.atanh(r)


def logit(p: float) -> float:
    return math.log(p / (1 - p))


def expit(x: float) -> float:
    return 1 / (1 + math.exp(-x)) if x >= 0 else math.exp(x) / (1 + math.exp(x))


def transform(measure: str, value: float) -> float:
    """Natural scale to analysis scale."""
    if measure in {"icc", "ccc", "correlation"}:
        if not -1 < value < 1:
            raise NotComputable(f"{measure} = {value} has no finite Fisher z")
        return fisher_z(value)
    if measure in {"proportion", "auc"}:
        if not 0 < value < 1:
            raise NotComputable(f"{measure} = {value} has no finite logit")
        return logit(value)
    if measure in {"ratio", "ratio_of_means"}:
        if value <= 0:
            raise NotComputable(f"ratio = {value} must be positive")
        return math.log(value)
    return value


def back_transform(measure: str, y: float) -> float:
    """Analysis scale to natural scale."""
    if measure in {"icc", "ccc", "correlation"}:
        return math.tanh(y)
    if measure in {"proportion", "auc"}:
        return expit(y)
    if measure in {"ratio", "ratio_of_means"}:
        return math.exp(y) if y < 700 else math.inf
    return y


def hanley_mcneil_variance(auc: float, n_pos: float, n_neg: float) -> float:
    """Variance of an AUC from its value and the class sizes (Hanley & McNeil 1982)."""
    q1 = auc / (2 - auc)
    q2 = 2 * auc**2 / (1 + auc)
    num = auc * (1 - auc) + (n_pos - 1) * (q1 - auc**2) + (n_neg - 1) * (q2 - auc**2)
    return num / (n_pos * n_neg)


def _need(d: dict, *names: str) -> list[float]:
    missing = [n for n in names if d.get(n) is None]
    if missing:
        raise NotComputable("missing " + ", ".join(missing))
    return [float(d[n]) for n in names]


def _has(d: dict, *names: str) -> bool:
    return all(d.get(n) is not None for n in names)


def _from_ci(measure: str, value: float, low: float, high: float, level: float) -> Effect:
    if not low - _EPS <= value <= high + _EPS:
        raise NotComputable(f"point estimate {value} lies outside its interval [{low}, {high}]")
    if high <= low:
        raise NotComputable("confidence interval has no width")
    crit = norm.ppf(0.5 + level / 200)
    y = transform(measure, value)
    warnings = []
    lo_b, hi_b = _BOUNDED.get(measure, (-math.inf, math.inf))
    if high >= hi_b or low <= lo_b:
        # A limit at the boundary has no finite transform. The other limit still carries the SE.
        if high >= hi_b and low <= lo_b:
            raise NotComputable("both confidence limits sit at the boundary")
        half = (y - transform(measure, low)) if high >= hi_b else (transform(measure, high) - y)
        warnings.append("one confidence limit at the boundary; SE taken from the other limit")
    else:
        y_lo, y_hi = transform(measure, low), transform(measure, high)
        half = (y_hi - y_lo) / 2
        if half > 0 and abs((y_hi + y_lo) / 2 - y) / half > 0.35:
            warnings.append("interval is markedly asymmetric on the analysis scale; check the extraction")
    if half <= 0:
        raise NotComputable("confidence interval has no width on the analysis scale")
    return Effect(y, (half / crit) ** 2, f"SE from the {level:g}% CI", warnings=warnings)


def _from_se(measure: str, value: float, se: float) -> Effect:
    """Delta method where the analysis scale differs from the reported one."""
    if se <= 0:
        raise NotComputable("standard error must be positive")
    y = transform(measure, value)
    if measure in {"icc", "ccc", "correlation"}:
        slope = 1 / (1 - value**2)
    elif measure in {"proportion", "auc"}:
        slope = 1 / (value * (1 - value))
    elif measure in {"ratio", "ratio_of_means"}:
        slope = 1 / value
    else:
        slope = 1.0
    return Effect(y, (slope * se) ** 2, "reported SE (delta method)" if slope != 1 else "reported SE")


def _auc_se(d: dict, suffix: str, level: float) -> float:
    """SE of one of two AUCs on the natural scale."""
    value = float(d["value" + suffix])
    lo, hi, se = d.get("ci_low" + suffix), d.get("ci_high" + suffix), d.get("se" + suffix)
    if se is not None:
        return float(se)
    if lo is not None and hi is not None:
        if not lo <= value <= hi or hi <= lo:
            raise NotComputable("AUC lies outside its interval")
        return (float(hi) - float(lo)) / (2 * norm.ppf(0.5 + level / 200))
    n_pos, n_neg = _need(d, "n_pos", "n_neg")
    return math.sqrt(hanley_mcneil_variance(value, n_pos, n_neg))


def compute_effect(
    measure: str,
    data: dict,
    *,
    design_effect: float = 1.0,
    paired_correlation: float = 0.5,
) -> Effect:
    """Effect and variance from whatever subset of statistics the paper reports.

    ``design_effect`` inflates the variance when the counted units are not independent. This matters
    in radiomics: "83% of 1,000 features were robust" is not 1,000 Bernoulli trials, because
    features are strongly correlated. ``paired_correlation`` is used only when two arms were
    measured on the same patients and the paper does not report the variance of the difference.
    """
    d = {k: v for k, v in data.items() if v is not None}
    level = float(d.get("ci_level") or 95)
    if measure not in MEASURES or measure == "sens_spec":
        raise NotComputable(f"unsupported measure '{measure}'")

    if measure == "proportion" and _has(d, "events", "total"):
        x, n = _need(d, "events", "total")
        if n <= 0 or not 0 <= x <= n:
            raise NotComputable(f"impossible count {x:g}/{n:g}")
        warnings = []
        if _has(d, "value") and abs(float(d["value"]) - x / n) > 0.015:
            warnings.append(f"reported proportion {d['value']} disagrees with {x:g}/{n:g}")
        n_eff = max(n / design_effect, 1.0)
        x_eff = x * n_eff / n
        if x == 0 or x == n:
            x_eff, n_eff = x_eff + 0.5, n_eff + 1
            warnings.append("0.5 continuity correction")
        note = "binomial variance on the logit"
        if design_effect != 1:
            note += f", design effect {design_effect:g}"
        return Effect(logit(x_eff / n_eff), 1 / x_eff + 1 / (n_eff - x_eff), note, n, warnings)

    if measure in {"mean", "mean_difference", "smd", "ratio_of_means"} and _has(d, "value", "sd", "n"):
        m1, s1, n1 = _need(d, "value", "sd", "n")
        if s1 <= 0 or n1 < 2:
            raise NotComputable("SD must be positive and n at least 2")
        if measure == "mean":
            return Effect(m1, s1**2 / n1, "SD and n", n1)
        if _has(d, "value2", "sd2", "n2"):
            m2, s2, n2 = _need(d, "value2", "sd2", "n2")
            if s2 <= 0 or n2 < 2:
                raise NotComputable("SD must be positive and n at least 2")
            if measure == "ratio_of_means":
                if m1 <= 0 or m2 <= 0:
                    raise NotComputable("ratio of means needs two positive means")
                var = s1**2 / (n1 * m1**2) + s2**2 / (n2 * m2**2)
                return Effect(math.log(m1 / m2), var, "means, SDs and n", n1 + n2)
            if measure == "mean_difference":
                return Effect(m1 - m2, s1**2 / n1 + s2**2 / n2, "means, SDs and n", n1 + n2)
            df = n1 + n2 - 2
            sp = math.sqrt(((n1 - 1) * s1**2 + (n2 - 1) * s2**2) / df)
            j = math.exp(math.lgamma(df / 2) - math.lgamma((df - 1) / 2)) / math.sqrt(df / 2)
            g = j * (m1 - m2) / sp
            return Effect(g, 1 / n1 + 1 / n2 + g**2 / (2 * (n1 + n2)), "Hedges' g", n1 + n2)

    if measure == "auc_difference" and _has(d, "value", "value2"):
        a1, a2 = _need(d, "value", "value2")
        if not (0 < a1 <= 1 and 0 < a2 <= 1):
            raise NotComputable("AUC outside (0, 1]")
        n = d.get("n") or ((d["n_pos"] + d["n_neg"]) if _has(d, "n_pos", "n_neg") else None)
        if _has(d, "se_diff"):
            return Effect(a1 - a2, float(d["se_diff"]) ** 2, "reported SE of the difference", n)
        if _has(d, "diff_ci_low", "diff_ci_high"):
            half = (float(d["diff_ci_high"]) - float(d["diff_ci_low"])) / 2
            if half <= 0:
                raise NotComputable("confidence interval of the difference has no width")
            return Effect(a1 - a2, (half / norm.ppf(0.5 + level / 200)) ** 2, "CI of the difference", n)
        s1, s2 = _auc_se(d, "", level), _auc_se(d, "2", level)
        paired = d.get("paired", True)
        r = paired_correlation if paired else 0.0
        note = f"two AUCs, assumed correlation {r:g}" if paired else "two independent AUCs"
        return Effect(a1 - a2, s1**2 + s2**2 - 2 * r * s1 * s2, note, n)

    (value,) = _need(d, "value")
    lo_b, hi_b = _BOUNDED.get(measure, (-math.inf, math.inf))
    if not lo_b <= value <= hi_b:
        raise NotComputable(f"{measure} = {value} is outside [{lo_b}, {hi_b}]; percentage not converted?")

    effect: Effect | None = None
    if _has(d, "ci_low", "ci_high"):
        effect = _from_ci(measure, value, float(d["ci_low"]), float(d["ci_high"]), level)
    elif _has(d, "se"):
        effect = _from_se(measure, value, float(d["se"]))
    elif measure == "icc" and _has(d, "n"):
        n, k = float(d["n"]), float(d.get("raters") or 2)
        if n <= 2 or k < 2:
            raise NotComputable("ICC variance needs n > 2 subjects and at least 2 measurements")
        if not -1 / (k - 1) < value < 1:
            raise NotComputable(f"ICC = {value} is outside its admissible range")
        # Large-sample variance of the ICC (Donner 1986), carried to Fisher's z by the delta method
        # so that every ICC, however many raters, lives on one analysis scale.
        var = 2 * (1 - value) ** 2 * (1 + (k - 1) * value) ** 2 / (k * (k - 1) * (n - 1))
        note = f"ICC with n={n:g}, {k:g} measurements"
        warnings = [] if _has(d, "raters") else ["number of measurements not reported; 2 assumed"]
        effect = Effect(fisher_z(value), var / (1 - value**2) ** 2, note, n, warnings)
    elif measure in {"correlation", "ccc"} and _has(d, "n"):
        n = float(d["n"])
        if n <= 3:
            raise NotComputable("correlation variance needs n > 3")
        y = transform(measure, value)
        if measure == "ccc":
            effect = Effect(y, 1 / (n - 2), "CCC with n (approximation 1/(n-2))", n)
        elif d.get("spearman"):
            effect = Effect(y, (1 + value**2 / 2) / (n - 3), "Spearman with n (Bonett-Wright)", n)
        else:
            effect = Effect(y, 1 / (n - 3), "Pearson with n", n)
    elif measure == "auc" and _has(d, "n_pos", "n_neg"):
        n_pos, n_neg = _need(d, "n_pos", "n_neg")
        if min(n_pos, n_neg) < 1:
            raise NotComputable("AUC needs at least one case in each class")
        y = transform(measure, value)
        var = hanley_mcneil_variance(value, n_pos, n_neg) / (value * (1 - value)) ** 2
        effect = Effect(y, var, "Hanley-McNeil from class sizes", n_pos + n_neg)
    if effect is None:
        raise NotComputable(
            "no confidence interval, standard error or sample size from which to derive a variance"
        )
    if effect.n is None:
        if _has(d, "n"):
            effect.n = float(d["n"])
        elif _has(d, "n_pos", "n_neg"):
            effect.n = float(d["n_pos"]) + float(d["n_neg"])
    return effect
