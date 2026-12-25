"""Pure statistics for the analysis tools: standard library only, no I/O, no data access.

Every function takes plain numbers and returns plain numbers, so each can be checked against a published
worked example. The methods and their sources:

- Exact Poisson interval for a count (Garwood 1936), from chi-square quantiles:
  lower = chi2(alpha/2; 2k) / 2, upper = chi2(1 - alpha/2; 2k + 2) / 2.
  The chi-square quantiles come from the regularised incomplete gamma: its series and continued fraction
  (Numerical Recipes 6.2) below a shape of 5,000, and from there Temme's uniform asymptotic expansion (Temme
  1979, SIAM J Math Anal 10:757; NIST DLMF 8.12), so a count of a billion takes no longer than a count of ten.
- Rate ratio with the log method on Poisson counts, and rate difference with the normal approximation on
  Poisson variances (Rothman KJ, Epidemiology: An Introduction, 2nd ed., 2012; Rothman, Greenland and Lash,
  Modern Epidemiology, 3rd ed., 2008, ch. 14). These large-sample intervals are not used below SMALL_COUNT (5)
  cases in a group: the rate ratio then uses the exact conditional interval (Clopper-Pearson limits for the
  binomial split of the cases between the groups), and the rate difference gets no interval.
- Annual percent change from a log-linear Poisson regression on year, fitted by Newton-Raphson, with the
  standard error scaled up for overdispersion (quasi-Poisson: Pearson chi-square / (n - 2)) and, when it is,
  a Student's t interval on n - 2 degrees of freedom (McCullagh and Nelder, Generalized Linear Models, 2nd ed.,
  1989, section 9.2.4); the t distribution through the regularised incomplete beta (Numerical Recipes 6.4).
- Direct age standardisation with the gamma interval of Fay MP, Feuer EJ. Confidence intervals for directly
  standardized rates: a method based on the gamma distribution. Stat Med 1997;16:791-801, as NCHS uses.
- Historical limits for notifiable diseases: Stroup DF, Williamson GD, Herndon JL, Karon JM. Detection of
  aberrations in the occurrence of notifiable diseases surveillance data. Stat Med 1989;8:323-329, the
  method behind the MMWR notifiable disease tables' Figure I.

- Random draws for the output-format rubric (format_choice.py). Uniforms come from SplitMix64 (Steele GL, Lea D,
  Flood CH. Fast splittable pseudorandom number generators. OOPSLA 2014:453-472), written out here so a seed
  gives the same sequence on every Python version and platform; it is for repeatable simulation, never for
  secrets. Standard normals by the Box-Muller transform
  (Box GEP, Muller ME. A note on the generation of random normal deviates. Ann Math Stat 1958;29:610-611); gamma
  variates by Marsaglia G, Tsang WW. A simple method for generating gamma variables. ACM Trans Math Softw
  2000;26:363-372, including its boost for a shape below 1 (Gamma(a) = Gamma(a + 1) x U^(1/a)); a Beta(a, b)
  as X / (X + Y) and a Dirichlet as independent gammas divided by their sum (Devroye L. Non-Uniform Random
  Variate Generation. Springer, 1986, ch. IX.4 and XI.4).
- Confidence of a Choice: (p_max - 1/n) / (1 - 1/n), the definition TypeSafe gives for its Choice output
  (docs.typesafe.ai); it says how settled a choice is, not whether it is right.
- Trend in a published rate or estimate: the annual (or weekly) percent change from a least-squares line fitted to
  the natural logarithm of the published figures, APC = 100 (e^b - 1), with a t-distribution interval on b: the
  method NCI's SEER*Stat uses for the annual percent change of published rates (SEER*Stat Rate Algorithms, "Annual
  Percent Change (APC)", https://seer.cancer.gov/seerstat/WebHelp/Rate_Algorithms.htm).
- Trend in a published percent: a least-squares line fitted to the percent itself, giving the change in percentage
  points per year (or week) with a t-distribution interval: the linear model of NCI's Joinpoint Regression Program
  (Kim HJ, Fay MP, Feuer EJ, Midthune DN. Permutation tests for joinpoint regression with applications to cancer
  rates. Stat Med 2000;19:335-351), used because a percent is a bounded share, not a count of events.
- Ratio and difference of two published estimates from their published 95% intervals: Altman DG, Bland JM.
  Interaction revisited: the difference between two estimates. BMJ 2003;326:219 (each standard error recovered
  from its interval, on the log scale for a ratio, then combined as for independent estimates).
- Whether two published 95% intervals overlap is shown as read and never used as a test: Schenker N, Gentleman
  JF. On judging the significance of differences by examining the overlap between confidence intervals. Am Stat
  2001;55:182-186 (overlapping intervals do not mean the difference is not significant).
- MMWR weeks: CDC's MMWR week (Sunday to Saturday; week 1 is the first week with at least four days in the
  calendar year), from CDC's "MMWR Weeks" fact sheet (https://ndc.services.cdc.gov/wp-content/uploads/MMWR_Week_overview.pdf).

The incomplete gamma function follows the series and continued-fraction forms in Press et al., Numerical
Recipes, 3rd ed., section 6.2, and the incomplete beta function (for Student's t) section 6.4; quantiles are found by safeguarded Newton steps inside a bisection bracket.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

_EPS = 1e-15
_MAX_ITER = 1000
_TINY = 1e-300
# From this shape up the incomplete gamma uses Temme's uniform expansion: the series and the continued fraction
# need about eight times the square root of the shape in terms, past _MAX_ITER from a shape near 10,000.
_LARGE_SHAPE = 5000.0


class StatsError(ValueError):
    """The numbers can't support this method (e.g. a zero count where a logarithm is needed)."""


def _is_positive(x: float) -> bool:
    return math.isfinite(x) and x > 0.0


def _is_non_negative(x: float) -> bool:
    return math.isfinite(x) and x >= 0.0


def _is_whole(x: float) -> bool:
    return math.isfinite(x) and x >= 0.0 and int(x) == x


def _exp_bounded(eta: float, msg: str) -> float:
    if not math.isfinite(eta) or eta > 700.0:
        raise StatsError(msg)
    return math.exp(eta)


def _pct_change(x: float) -> float:
    if not math.isfinite(x) or x > 700.0:
        raise StatsError("the trend interval is too wide to express as a percent change")
    return 100.0 * math.expm1(x)


@dataclass(frozen=True)
class Estimate:
    value: float
    lower: float
    upper: float


# ---------------------------------------------------------------------------------- distributions


def _not_converged() -> StatsError:
    return StatsError("this interval could not be worked out to full precision, so none is given")


def _gamma_large(a: float, x: float) -> float:
    """Regularised lower incomplete gamma P(a, x) for a large shape, in constant time: Temme's uniform asymptotic
    expansion (Temme 1979, SIAM J Math Anal 10:757; NIST DLMF 8.12.3 to 8.12.4, with the Taylor series of its
    coefficients c0 and c1 about eta = 0). Its error from a shape of 5,000 up is at the level of rounding for
    the tail probabilities intervals use; beyond the cut-off below (a tail under about 1e-40) it gives 0 or 1, so
    quantiles are not meaningful for a p that far out."""
    u = (x - a) / a
    if u <= -1.0:  # x so far below the shape that u rounds to -1
        return 0.0
    half = u - math.log1p(u)  # eta squared / 2, with the sign of eta that of u
    eta = math.copysign(math.sqrt(2.0 * half), u)
    if abs(eta) > 0.2:  # a x eta^2 / 2 is at least 100 here: a tail below about 1e-40
        return 0.0 if u < 0 else 1.0
    c0 = -1 / 3 + eta * (1 / 12 + eta * (-2 / 135 + eta * (1 / 864 + eta / 2835)))
    c1 = -1 / 540 - eta / 288
    rest = math.exp(-a * half) / math.sqrt(2.0 * math.pi * a) * (c0 + c1 / a)
    return 0.5 * math.erfc(-eta * math.sqrt(a / 2.0)) - rest


def _gamma_series(a: float, x: float) -> float:
    """Regularised lower incomplete gamma P(a, x) by its power series (good for x < a + 1)."""
    term = 1.0 / a
    total = term
    ap = a
    for _ in range(_MAX_ITER):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * _EPS:
            break
    else:
        raise _not_converged()
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_cf(a: float, x: float) -> float:
    """Regularised upper incomplete gamma Q(a, x) by its continued fraction (modified Lentz; x >= a + 1)."""
    b = x + 1.0 - a
    c = 1.0 / _TINY
    d = 1.0 / b
    h = d
    for i in range(1, _MAX_ITER):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < _TINY:
            d = _TINY
        c = b + an / c
        if abs(c) < _TINY:
            c = _TINY
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    else:
        raise _not_converged()
    return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def gamma_cdf(x: float, shape: float) -> float:
    """P(X <= x) for X ~ Gamma(shape, scale 1)."""
    if not _is_positive(shape):
        raise StatsError("gamma shape must be positive")
    if not math.isfinite(x):
        raise StatsError("x must be finite")
    if x <= 0:
        return 0.0
    if shape >= _LARGE_SHAPE:
        return _gamma_large(shape, x)
    if x < shape + 1.0:
        return _gamma_series(shape, x)
    return 1.0 - _gamma_cf(shape, x)


def gamma_quantile(p: float, shape: float) -> float:
    """The x with P(X <= x) = p for X ~ Gamma(shape, scale 1)."""
    if not 0.0 < p < 1.0:
        raise StatsError("probability must be strictly between 0 and 1")
    if not _is_positive(shape):
        raise StatsError("gamma shape must be positive")
    lo, hi = 0.0, max(1.0, shape)
    while gamma_cdf(hi, shape) < p:
        lo, hi = hi, hi * 2.0
    x = 0.5 * (lo + hi)
    for _ in range(400):
        f = gamma_cdf(x, shape) - p
        if f == 0.0:
            return x
        if f > 0:
            hi = x
        else:
            lo = x
        dens = math.exp((shape - 1.0) * math.log(x) - x - math.lgamma(shape))
        step = x - f / dens if dens > 0 else lo
        nxt = step if lo < step < hi else 0.5 * (lo + hi)
        if abs(nxt - x) <= 1e-15 * x:
            return nxt
        x = nxt
    return x


def chi2_quantile(p: float, df: float) -> float:
    """Chi-square quantile: a chi-square with df degrees of freedom is 2 x Gamma(df / 2)."""
    return 2.0 * gamma_quantile(p, df / 2.0)


def normal_quantile(p: float) -> float:
    """Standard normal quantile by bisection on the error function (exact to about 1e-12)."""
    if not 0.0 < p < 1.0:
        raise StatsError("probability must be strictly between 0 and 1")
    lo, hi = -40.0, 40.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if 0.5 * math.erfc(-mid / math.sqrt(2.0)) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _beta_cf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularised incomplete beta (Press et al., Numerical Recipes, 3rd ed., 6.4)."""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > _TINY else _TINY)
    h = d
    for m in range(1, _MAX_ITER + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > _TINY else _TINY)
        c = 1.0 + aa / c if abs(1.0 + aa / c) > _TINY else _TINY
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > _TINY else _TINY)
        c = 1.0 + aa / c if abs(1.0 + aa / c) > _TINY else _TINY
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            return h
    raise StatsError("the incomplete beta function did not converge")


def beta_inc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b) (Press et al., Numerical Recipes, 3rd ed., section 6.4)."""
    if not _is_positive(a) or not _is_positive(b):
        raise StatsError("beta parameters must be positive")
    if not 0.0 <= x <= 1.0:
        raise StatsError("x must be between 0 and 1")
    if x in (0.0, 1.0):
        return x
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_cf(a, b, x) / a
    return 1.0 - front * _beta_cf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """Student's t distribution function: P(T <= t) = 1 - I_{df/(df+t^2)}(df/2, 1/2) / 2 for t >= 0
    (Press et al., Numerical Recipes, 3rd ed., section 6.14)."""
    if not _is_positive(df):
        raise StatsError("degrees of freedom must be positive")
    if not math.isfinite(t):
        raise StatsError("t must be finite")
    tail = 0.5 * beta_inc(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p: float, df: float) -> float:
    """Student's t quantile by bisection on t_cdf (to about 1e-10)."""
    if not 0.0 < p < 1.0:
        raise StatsError("probability must be strictly between 0 and 1")
    lo, hi = -1e6, 1e6
    for _ in range(300):
        mid = 0.5 * (lo + hi)
        if t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _alpha(level: float) -> float:
    if not 0.0 < level < 1.0:
        raise StatsError("confidence level must be between 0 and 1")
    return 1.0 - level


# ---------------------------------------------------------------------------------- counts and rates


def poisson_exact_ci(count: int, level: float = 0.95) -> tuple[float, float]:
    """Exact (Garwood) interval for the mean of a Poisson count."""
    if not _is_whole(count):
        raise StatsError("a count must be a whole number, zero or more")
    a = _alpha(level)
    lower = 0.0 if count == 0 else chi2_quantile(a / 2.0, 2.0 * count) / 2.0
    upper = chi2_quantile(1.0 - a / 2.0, 2.0 * count + 2.0) / 2.0
    return lower, upper


def crude_rate(count: int, population: float, per: float = 100_000.0, level: float = 0.95) -> Estimate:
    """Count / population x per, with the exact Poisson interval (population treated as known)."""
    if not _is_positive(population):
        raise StatsError("population must be positive")
    if not _is_positive(per):
        raise StatsError("rate multiplier must be positive")
    lo, hi = poisson_exact_ci(count, level)
    k = per / population
    return Estimate(count * k, lo * k, hi * k)


def rate_ratio(a: int, pop_a: float, b: int, pop_b: float, level: float = 0.95) -> Estimate:
    """(a / pop_a) / (b / pop_b) with the log-method interval: SE(log RR) = sqrt(1/a + 1/b)."""
    if not _is_positive(a) or not _is_positive(b):
        raise StatsError("a rate ratio needs at least one case in each group")
    if not _is_positive(pop_a) or not _is_positive(pop_b):
        raise StatsError("population must be positive")
    rr = (a / pop_a) / (b / pop_b)
    half = normal_quantile(1.0 - _alpha(level) / 2.0) * math.sqrt(1.0 / a + 1.0 / b)
    hi_mult = _exp_bounded(half, "the rate ratio interval is too wide to compute")
    return Estimate(rr, rr * math.exp(-half), rr * hi_mult)


# Below this many cases in either group the large-sample (log and normal) intervals are not trusted: the rate
# ratio switches to the exact conditional interval and the rate difference gets no interval.
SMALL_COUNT = 5


def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), summing the shorter tail in log space."""
    if k < 0:
        return 0.0
    if k >= n or p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    lp, lq = math.log(p), math.log1p(-p)

    def pmf(i: int) -> float:
        return math.exp(
            math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq
        )

    if k <= n // 2:
        return min(1.0, math.fsum(pmf(i) for i in range(k + 1)))
    return max(0.0, 1.0 - math.fsum(pmf(i) for i in range(k + 1, n + 1)))


def _solve_p(f: Callable[[float], float], target: float) -> float:
    """The p in (0, 1) where the decreasing function f(p) equals target, by bisection."""
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if f(mid) > target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def binomial_exact_ci(x: int, n: int, level: float = 0.95) -> tuple[float, float]:
    """Clopper-Pearson exact interval for a binomial proportion x / n (Clopper and Pearson, Biometrika 1934)."""
    if not _is_whole(x) or not _is_whole(n) or n <= 0 or x > n:
        raise StatsError("a proportion needs 0 <= x <= n and n > 0, both whole numbers")
    a = _alpha(level)
    # lower: P(X >= x; p) = alpha/2, i.e. P(X <= x - 1; p) = 1 - alpha/2; upper: P(X <= x; p) = alpha/2.
    lower = 0.0 if x == 0 else _solve_p(lambda p: _binom_cdf(x - 1, n, p), 1.0 - a / 2.0)
    upper = 1.0 if x == n else _solve_p(lambda p: _binom_cdf(x, n, p), a / 2.0)
    return lower, upper


def rate_ratio_exact(a: int, pop_a: float, b: int, pop_b: float, level: float = 0.95) -> Estimate:
    """Rate ratio with the exact conditional interval: given a + b cases, a is binomial with
    pi = RR pop_a / (RR pop_a + pop_b); the Clopper-Pearson limits for pi convert to limits for RR
    (Rothman, Greenland and Lash, Modern Epidemiology, 3rd ed., ch. 14). Works with a = 0; refuses b = 0."""
    if not _is_whole(a) or not _is_whole(b):
        raise StatsError("counts must be whole numbers, zero or more")
    if not _is_positive(pop_a) or not _is_positive(pop_b):
        raise StatsError("population must be positive")
    if b == 0:
        raise StatsError("the comparison group has no cases, so the rate ratio has no upper limit")
    lo, hi = binomial_exact_ci(a, a + b, level)
    k = pop_b / pop_a
    return Estimate((a / pop_a) / (b / pop_b), lo / (1.0 - lo) * k, hi / (1.0 - hi) * k)


def rate_difference(
    a: int, pop_a: float, b: int, pop_b: float, per: float = 100_000.0, level: float = 0.95
) -> Estimate:
    """a / pop_a - b / pop_b (per `per`), with SE = sqrt(a / pop_a^2 + b / pop_b^2) (Poisson variances)."""
    if not _is_non_negative(a) or not _is_non_negative(b):
        raise StatsError("counts can't be negative")
    if not _is_positive(pop_a) or not _is_positive(pop_b):
        raise StatsError("population must be positive")
    if not _is_positive(per):
        raise StatsError("rate multiplier must be positive")
    rd = (a / pop_a - b / pop_b) * per
    se = math.sqrt(a / pop_a**2 + b / pop_b**2) * per
    half = normal_quantile(1.0 - _alpha(level) / 2.0) * se
    return Estimate(rd, rd - half, rd + half)


# ---------------------------------------------------------------------------------- trend


@dataclass(frozen=True)
class TrendFit:
    apc: float  # annual percent change
    lower: float
    upper: float
    slope: float  # log rate change per year
    se: float  # standard error of the slope, after any overdispersion scaling
    dispersion: float  # Pearson chi-square / (n - 2); 1 means no extra-Poisson variation
    n: int


def _poisson_mu(logp: list[float], t: list[float], a: float, b: float) -> list[float]:
    return [
        _exp_bounded(lp + a + b * ti, "the counts can't support a trend fit")
        for lp, ti in zip(logp, t, strict=True)
    ]


def _poisson_info(mu: list[float], t: list[float]) -> tuple[float, float, float, float]:
    i00 = sum(mu)
    i01 = sum(m * ti for m, ti in zip(mu, t, strict=True))
    i11 = sum(m * ti * ti for m, ti in zip(mu, t, strict=True))
    return i00, i01, i11, i00 * i11 - i01 * i01


def _poisson_se_and_dispersion(
    counts: Sequence[float], mu: list[float], t: list[float], n: int
) -> tuple[float, float]:
    i00, _, _, det = _poisson_info(mu, t)
    if not _is_positive(det) or any(m <= 0.0 for m in mu):
        raise StatsError("the counts can't support a trend fit")
    var_b = i00 / det
    dispersion = sum((c - m) ** 2 / m for c, m in zip(counts, mu, strict=True)) / (n - 2) if n > 2 else 1.0
    if not _is_non_negative(dispersion):
        raise StatsError("the counts can't support a trend fit")
    return math.sqrt(var_b * max(1.0, dispersion)), dispersion


def poisson_trend(
    years: Sequence[float],
    counts: Sequence[float],
    populations: Sequence[float] | None = None,
    level: float = 0.95,
) -> TrendFit:
    """Fit log E[count] = log(population) + a + b * year by maximum likelihood; APC = 100 (e^b - 1).

    Without populations the offset is zero (a trend in counts). The interval is Wald on b, with the standard
    error multiplied by sqrt(dispersion) when the Pearson dispersion exceeds 1 (quasi-Poisson).

    The interval is not continuous in the dispersion, by design: at or below 1 the Poisson variance is taken as
    known (normal quantile); above 1 it is estimated from n - 2 residual degrees of freedom (Student's t). With
    few points the half-width can jump several-fold as the dispersion crosses 1 (with n = 3, from 1.96 to about
    12.7 standard errors), which get_trend's method note says.
    """
    n = len(years)
    if n != len(counts) or (populations is not None and len(populations) != n):
        raise StatsError("years, counts and populations must line up")
    if n < 3:
        raise StatsError("a trend needs at least three points")
    if not all(math.isfinite(y) for y in years) or len(set(years)) < 2:
        raise StatsError("a trend needs at least two different years")
    if not all(_is_non_negative(c) for c in counts):
        raise StatsError("counts can't be negative")
    pops = list(populations) if populations is not None else [1.0] * n
    if not all(_is_positive(p) for p in pops):
        raise StatsError("population must be positive")
    total = float(sum(counts))
    if not _is_positive(total):
        raise StatsError("every count is zero, so there is no trend to estimate")
    t_mean = sum(years) / n
    t = [y - t_mean for y in years]
    logp = [math.log(p) for p in pops]
    a = math.log(total / sum(pops))
    b = 0.0
    converged = False
    for _ in range(100):
        mu = _poisson_mu(logp, t, a, b)
        u0 = sum(c - m for c, m in zip(counts, mu, strict=True))
        u1 = sum((c - m) * ti for c, m, ti in zip(counts, mu, t, strict=True))
        i00, i01, i11, det = _poisson_info(mu, t)
        if not _is_positive(det):
            raise StatsError("the counts can't support a trend fit")
        da = (i11 * u0 - i01 * u1) / det
        db = (i00 * u1 - i01 * u0) / det
        a += da
        b += db
        if abs(b) > 20:
            raise StatsError("the counts can't support a trend fit (all cases fall at one end)")
        if abs(da) < 1e-12 and abs(db) < 1e-12:
            converged = True
            break
    if not converged:
        raise StatsError("the trend fit did not settle on an answer")
    mu = _poisson_mu(logp, t, a, b)
    se, dispersion = _poisson_se_and_dispersion(counts, mu, t, n)
    # With the dispersion estimated from the data (quasi-Poisson), the slope's interval uses Student's t on n - 2
    # degrees of freedom, not the normal, as for any variance estimated from n - 2 residual degrees of freedom
    # (McCullagh P, Nelder JA. Generalized Linear Models, 2nd ed., 1989, section 9.2.4). Without
    # overdispersion the Poisson variance is known and the Wald interval uses the normal quantile.
    q = 1.0 - _alpha(level) / 2.0
    half = (t_quantile(q, n - 2) if dispersion > 1.0 else normal_quantile(q)) * se
    return TrendFit(
        apc=_pct_change(b),
        lower=_pct_change(b - half),
        upper=_pct_change(b + half),
        slope=b,
        se=se,
        dispersion=dispersion,
        n=n,
    )


@dataclass(frozen=True)
class LineFit:
    """A least-squares line through published figures over time."""

    change: float  # percent change per time unit (log scale) or change in the figure's own units (linear)
    lower: float
    upper: float
    slope: float
    se: float
    n: int
    log_scale: bool


def _sq(x: float, msg: str) -> float:
    if not math.isfinite(x) or abs(x) > 1e150:
        raise StatsError(msg)
    return x * x


def _inv_var(se: float) -> float:
    if se < 1e-150:
        raise StatsError("a published interval is too narrow to weight the trend fit")
    return 0.0 if se > 1e150 else 1.0 / (se * se)


def _validate_trend_series(times: Sequence[float], values: Sequence[float], log_scale: bool) -> list[float]:
    if len(times) < 3:
        raise StatsError("a trend needs at least three points")
    if not all(math.isfinite(t) for t in times) or len(set(times)) < 2:
        raise StatsError("a trend needs at least two different times")
    if not all(math.isfinite(v) for v in values):
        raise StatsError("values must be finite")
    if log_scale and any(v <= 0 for v in values):
        raise StatsError("a figure of zero has no logarithm, so a percent change can't be fitted")
    return [math.log(v) for v in values] if log_scale else [float(v) for v in values]


def least_squares_trend(
    times: Sequence[float],
    values: Sequence[float],
    *,
    log_scale: bool,
    intervals: Sequence[tuple[float, float]] | None = None,
    level: float = 0.95,
) -> LineFit:
    """Fit value (or ln value, when log_scale) = a + b t by least squares, with a t(n - 2) interval on b.

    log_scale: the change is 100 (e^b - 1) percent per time unit (SEER*Stat's annual percent change of rates).
    Otherwise the change is b, in the figure's own units per time unit (Joinpoint's linear model, for a percent).
    intervals: each figure's published 95% interval. The fit is then weighted by 1 / SE^2, each SE recovered from
    its interval on the fitted scale (Joinpoint's weighted least squares with standard errors given), and the
    standard error of b is scaled up when the points scatter more than their intervals allow (residual mean
    square above 1), never down.
    """
    if intervals is not None:
        return _weighted_trend(times, values, intervals, log_scale, level)
    n = len(times)
    if n != len(values):
        raise StatsError("times and values must line up")
    y = _validate_trend_series(times, values, log_scale)
    t_mean = sum(times) / n
    y_mean = sum(y) / n
    sxx = sum(_sq(t - t_mean, "the times can't support a trend fit") for t in times)
    if not _is_positive(sxx):
        raise StatsError("the times can't support a trend fit")
    b = sum((t - t_mean) * (v - y_mean) for t, v in zip(times, y, strict=True)) / sxx
    a = y_mean - b * t_mean
    rss = sum(
        _sq(v - a - b * t, "the values are too large to fit a trend") for t, v in zip(times, y, strict=True)
    )
    if not _is_non_negative(rss):
        raise StatsError("the values are too large to fit a trend")
    se = math.sqrt(rss / (n - 2) / sxx)
    half = t_quantile(1.0 - _alpha(level) / 2.0, n - 2) * se
    if log_scale:
        return LineFit(_pct_change(b), _pct_change(b - half), _pct_change(b + half), b, se, n, True)
    return LineFit(b, b - half, b + half, b, se, n, False)


def _weighted_trend(
    times: Sequence[float],
    values: Sequence[float],
    intervals: Sequence[tuple[float, float]],
    log_scale: bool,
    level: float,
) -> LineFit:
    n = len(times)
    if not n == len(values) == len(intervals):
        raise StatsError("times, values and intervals must line up")
    y = _validate_trend_series(times, values, log_scale)
    se = [_se_from_interval(lo, hi, level, log_scale) for lo, hi in intervals]
    if any(not _is_positive(x) for x in se):
        raise StatsError("a published interval of zero width gives the point no weight to fit with")
    w = [_inv_var(x) for x in se]
    sw = sum(w)
    if not _is_positive(sw):
        raise StatsError("published intervals are too wide to weight the trend fit")
    t_bar = sum(wi * t for wi, t in zip(w, times, strict=True)) / sw
    y_bar = sum(wi * v for wi, v in zip(w, y, strict=True)) / sw
    sxx = sum(
        wi * _sq(t - t_bar, "the weighted times can't support a trend fit")
        for wi, t in zip(w, times, strict=True)
    )
    if not _is_positive(sxx):
        raise StatsError("the weighted times can't support a trend fit")
    b = sum(wi * (t - t_bar) * (v - y_bar) for wi, t, v in zip(w, times, y, strict=True)) / sxx
    a = y_bar - b * t_bar
    scale = sum(
        wi * _sq(v - a - b * t, "the values are too large to fit a trend")
        for wi, t, v in zip(w, times, y, strict=True)
    ) / (n - 2)
    if not _is_non_negative(scale):
        raise StatsError("the values are too large to fit a trend")
    se_b = math.sqrt(max(1.0, scale) / sxx)
    half = t_quantile(1.0 - _alpha(level) / 2.0, n - 2) * se_b
    if log_scale:
        return LineFit(_pct_change(b), _pct_change(b - half), _pct_change(b + half), b, se_b, n, True)
    return LineFit(b, b - half, b + half, b, se_b, n, False)


def _se_from_interval(lower: float, upper: float, level: float, log_scale: bool) -> float:
    if not math.isfinite(lower) or not math.isfinite(upper):
        raise StatsError("a published interval's limits must be finite")
    if lower > upper:
        raise StatsError("a published interval's lower limit is above its upper limit")
    if log_scale and lower <= 0:
        raise StatsError(
            "a published interval reaching zero has no logarithm, so no ratio interval can be found"
        )
    width = math.log(upper) - math.log(lower) if log_scale else upper - lower
    return width / (2.0 * normal_quantile(1.0 - _alpha(level) / 2.0))


def ratio_of_estimates(
    a: float, a_ci: tuple[float, float], b: float, b_ci: tuple[float, float], level: float = 0.95
) -> Estimate:
    """a / b with the interval of Altman and Bland (BMJ 2003): SE(ln a) from a's published interval,
    (ln U - ln L) / (2 z), likewise for b, and SE(ln a/b) = sqrt(SE_a^2 + SE_b^2), for independent estimates."""
    if not _is_positive(a) or not _is_positive(b):
        raise StatsError("a ratio needs two figures above zero")
    se = math.hypot(_se_from_interval(*a_ci, level, True), _se_from_interval(*b_ci, level, True))
    half = normal_quantile(1.0 - _alpha(level) / 2.0) * se
    r = a / b
    hi_mult = _exp_bounded(half, "the ratio interval is too wide to compute")
    return Estimate(r, r * math.exp(-half), r * hi_mult)


def difference_of_estimates(
    a: float, a_ci: tuple[float, float], b: float, b_ci: tuple[float, float], level: float = 0.95
) -> Estimate:
    """a - b with the interval of Altman and Bland (BMJ 2003): SE from each published interval, (U - L) / (2 z),
    and SE(a - b) = sqrt(SE_a^2 + SE_b^2), for independent estimates."""
    if not math.isfinite(a) or not math.isfinite(b):
        raise StatsError("estimates must be finite")
    se = math.hypot(_se_from_interval(*a_ci, level, False), _se_from_interval(*b_ci, level, False))
    half = normal_quantile(1.0 - _alpha(level) / 2.0) * se
    return Estimate(a - b, a - b - half, a - b + half)


def mmwr_week(day: date) -> tuple[int, int]:
    """(MMWR year, MMWR week) of the Sunday-to-Saturday week holding `day`. Week 1 is the first week with at least
    four days in the calendar year, so the year is the year of the week's Wednesday (CDC, MMWR Weeks fact sheet)."""
    sunday = day - timedelta(days=day.isoweekday() % 7)
    wednesday = sunday + timedelta(days=3)
    return wednesday.year, (wednesday.timetuple().tm_yday - 1) // 7 + 1


# ---------------------------------------------------------------------------------- age adjustment


def direct_standardize(
    counts: Sequence[int],
    populations: Sequence[float],
    standard: Sequence[float],
    per: float = 100_000.0,
    level: float = 0.95,
) -> Estimate:
    """Directly age-standardised rate with the Fay-Feuer gamma interval.

    w_i = standard_i / (sum(standard) x population_i); rate y = sum w_i d_i; v = sum w_i^2 d_i;
    lower = Gamma quantile(alpha/2; shape y^2/v, scale v/y); upper uses y + w_max and v + w_max^2
    (Fay and Feuer 1997, equations 4-5). With one age group this is exactly the Garwood interval.
    """
    if not (len(counts) == len(populations) == len(standard)) or not counts:
        raise StatsError("counts, populations and standard weights must line up, one per age group")
    if not all(_is_whole(c) for c in counts):
        raise StatsError("counts must be whole numbers, zero or more")
    if not all(_is_positive(p) for p in populations):
        raise StatsError("every age group needs a positive population")
    if not all(_is_non_negative(s) for s in standard) or not _is_positive(sum(standard)):
        raise StatsError("standard weights must be non-negative and not all zero")
    if not _is_positive(per):
        raise StatsError("rate multiplier must be positive")
    a = _alpha(level)
    total_std = float(sum(standard))
    w = [s / (total_std * p) for s, p in zip(standard, populations, strict=True)]
    y = sum(wi * d for wi, d in zip(w, counts, strict=True))
    v = sum(wi * wi * d for wi, d in zip(w, counts, strict=True))
    wm = max(w)
    lower = 0.0 if y == 0 else gamma_quantile(a / 2.0, y * y / v) * (v / y)
    upper = gamma_quantile(1.0 - a / 2.0, (y + wm) ** 2 / (v + wm * wm)) * ((v + wm * wm) / (y + wm))
    return Estimate(y * per, lower * per, upper * per)


# ---------------------------------------------------------------------------------- aberration detection


@dataclass(frozen=True)
class Signal:
    current: float
    mean: float
    sd: float
    ratio: float  # current / mean of the historical totals
    lower_limit: float  # in ratio units: 1 - 2 SD / mean (never below 0)
    upper_limit: float  # 1 + 2 SD / mean
    flag: str  # "above", "below" or "within"


def historical_limits(current: float, history: Sequence[float]) -> Signal:
    """Stroup et al. 1989: compare the current 4-week total with 15 historical 4-week totals.

    The ratio current / mean(history) is flagged when it lies beyond 1 +/- 2 SD / mean, the historical limits
    in ratio units, which is the same as the current total lying beyond mean +/- 2 SD.
    """
    if len(history) < 2:
        raise StatsError("historical limits need at least two historical totals")
    if not _is_non_negative(current) or not all(_is_non_negative(h) for h in history):
        raise StatsError("counts can't be negative")
    n = len(history)
    mean = sum(history) / n
    if not _is_positive(mean):
        raise StatsError("no cases in any comparison period, so the ratio is undefined")
    sd = math.sqrt(sum((h - mean) ** 2 for h in history) / (n - 1))
    ratio = current / mean
    upper = 1.0 + 2.0 * sd / mean
    lower = max(0.0, 1.0 - 2.0 * sd / mean)
    flag = "above" if ratio > upper else "below" if ratio < lower else "within"
    return Signal(current, mean, sd, ratio, lower, upper, flag)


# ---------------------------------------------------------------------------------- random draws


_MASK64 = (1 << 64) - 1


class SplitMix64:
    """SplitMix64 (Steele, Lea and Flood 2014): a 64-bit state advanced by the golden-ratio increment, mixed by
    two multiply-xorshift rounds. random() takes the top 53 bits, a uniform in [0, 1)."""

    def __init__(self, seed: int) -> None:
        self.state = seed & _MASK64

    def next64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & _MASK64
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
        return z ^ (z >> 31)

    def random(self) -> float:
        return (self.next64() >> 11) * 2.0**-53


def normal_draw(rng: SplitMix64) -> float:
    """One standard normal by Box-Muller, from two uniforms in (0, 1]."""
    u1 = 1.0 - rng.random()  # random() is in [0, 1); 1 - it is in (0, 1], so the logarithm is finite
    u2 = rng.random()
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)


def gamma_draw(rng: SplitMix64, shape: float) -> float:
    """One Gamma(shape, 1) by Marsaglia and Tsang (2000); a shape below 1 uses their boost."""
    if not shape > 0.0 or math.isinf(shape):
        raise StatsError("a gamma shape must be a positive number")
    if shape < 1.0:
        return gamma_draw(rng, shape + 1.0) * float((1.0 - rng.random()) ** (1.0 / shape))
    d = shape - 1.0 / 3.0
    c = 1.0 / math.sqrt(9.0 * d)
    while True:
        x = normal_draw(rng)
        v = 1.0 + c * x
        if v <= 0.0:
            continue
        v = v * v * v
        u = 1.0 - rng.random()
        if math.log(u) < 0.5 * x * x + d - d * v + d * math.log(v):
            return float(d * v)


def beta_draw(rng: SplitMix64, a: float, b: float) -> float:
    """One Beta(a, b) as X / (X + Y) with X ~ Gamma(a), Y ~ Gamma(b)."""
    x = gamma_draw(rng, a)
    y = gamma_draw(rng, b)
    total = max(x + y, _TINY)  # only an underflow of both draws could make the sum zero
    return x / total


def dirichlet_draw(rng: SplitMix64, alphas: Sequence[float]) -> list[float]:
    """One Dirichlet(alphas): independent Gamma(alpha_i) draws divided by their sum."""
    if not alphas:
        raise StatsError("a Dirichlet needs at least one weight")
    g = [gamma_draw(rng, a) for a in alphas]
    total = max(sum(g), _TINY)  # only an underflow of every draw could make the sum zero
    return [x / total for x in g]


def choice_confidence(p_max: float, n: int) -> float:
    """How settled a choice among n options is: 0 when p_max = 1/n (a coin toss), 1 when p_max = 1."""
    if n < 1 or not 0.0 <= p_max <= 1.0:
        raise StatsError("need at least one option and a probability between 0 and 1")
    if n == 1:
        return 1.0
    return max(0.0, (p_max - 1.0 / n) / (1.0 - 1.0 / n))


# ---------------------------------------------------------------------------------- standard populations

# 2000 US standard population (Census P25-1130), as age-adjustment weights per million.
# 11 groups: Klein RJ, Schoenborn CA. Age adjustment using the 2000 projected U.S. population. Healthy People
# 2010 Statistical Notes no. 20. NCHS, 2001, table 2, distribution #1 (https://www.cdc.gov/nchs/data/statnt/statnt20.pdf).
# 19 groups: NCI SEER, Standard Populations - 19 Age Groups (https://seer.cancer.gov/stdpopulations/stdpop.19ages.html).
# Ages are (lowest, highest) in completed years; None means "and over". Both checked live 2026-11-24.
US2000_STD_11: tuple[tuple[int, int | None, int], ...] = (
    (0, 0, 13_818), (1, 4, 55_317), (5, 14, 145_565), (15, 24, 138_646), (25, 34, 135_573),
    (35, 44, 162_613), (45, 54, 134_834), (55, 64, 87_247), (65, 74, 66_037), (75, 84, 44_842),
    (85, None, 15_508),
)  # fmt: skip
US2000_STD_19: tuple[tuple[int, int | None, int], ...] = (
    (0, 0, 13_818), (1, 4, 55_317), (5, 9, 72_533), (10, 14, 73_032), (15, 19, 72_169), (20, 24, 66_478),
    (25, 29, 64_529), (30, 34, 71_044), (35, 39, 80_762), (40, 44, 81_851), (45, 49, 72_118),
    (50, 54, 62_716), (55, 59, 48_454), (60, 64, 38_793), (65, 69, 34_264), (70, 74, 31_773),
    (75, 79, 26_999), (80, 84, 17_842), (85, None, 15_508),
)  # fmt: skip
