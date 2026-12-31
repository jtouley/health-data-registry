"""Exact intervals at large counts, against scipy's stored figures (scipy.stats.chi2.ppf and gamma.ppf)."""

from __future__ import annotations

import time

import pytest

from health_data_registry import stats

# (count, chi2.ppf(.025, 2n) / 2, chi2.ppf(.975, 2n + 2) / 2)
POISSON = [
    (1, 0.025317807984289876, 5.571643390938898),
    (2, 0.24220927854396496, 7.22468766772396),
    (10, 4.7953886961324335, 18.39035604201778),
    (100, 81.36399125092314, 121.62679379242638),
    (1000, 938.9730184076952, 1063.952136016302),
    (4999, 4861.373048666637, 5139.535089943795),
    (5000, 4862.359188694899, 5140.5489485350045),
    (10_000, 9804.952467260184, 10197.951624661473),
    (250_000, 249020.96550432124, 250981.93076097712),
    (500_000, 498615.04357164504, 501387.8521198664),
    (1_600_000, 1597521.7671596273, 1602481.1279209119),
    (10_000_000, 9993802.996884268, 10006199.897731498),
    (100_000_000, 99980401.30732474, 100019601.58707914),
    (1_000_000_000, 999938021.4439279, 1000061981.4504089),
]
# (p, shape, gamma.ppf(p, shape))
GAMMA = [
    (0.025, 7.3, 3.0036251880626157),
    (0.975, 0.4, 2.224716149182294),
    (0.025, 5000.5, 4862.852259228797),
    (0.975, 12345.67, 12564.389296364372),
    (0.025, 2_500_000.25, 2496902.2219451996),
    (0.5, 1_000_000_000.5, 1000000000.1666666),
]


@pytest.mark.parametrize(("count", "lower", "upper"), POISSON)
def test_the_exact_interval_is_right_at_any_count(count: int, lower: float, upper: float) -> None:
    start = time.perf_counter()
    got = stats.poisson_exact_ci(count)
    assert time.perf_counter() - start < 1.0
    assert got == pytest.approx((lower, upper), rel=1e-11)


@pytest.mark.parametrize(("p", "shape", "expected"), GAMMA)
def test_a_gamma_quantile_of_any_shape(p: float, shape: float, expected: float) -> None:
    assert stats.gamma_quantile(p, shape) == pytest.approx(expected, rel=1e-11)


def test_small_counts_give_the_figures_they_gave_before() -> None:
    before = {
        0: (0.0, 3.688879454113936),
        1: (0.025317807984289897, 5.571643390938895),
        10: (4.795388696132431, 18.390356042017785),
        1000: (938.9730184076909, 1063.9521360163094),
        4998: (
            4860.386910024885,
            5138.521229966536,
        ),  # the largest count whose two shapes are both below the switch
    }
    for count, figures in before.items():
        assert stats.poisson_exact_ci(count) == pytest.approx(figures, rel=1e-13)


def test_a_tiny_x_of_a_large_shape_is_zero_not_an_error() -> None:
    assert stats.gamma_cdf(1e-20, 5000.0) == 0.0


def test_the_age_adjusted_interval_is_right_for_a_large_total() -> None:
    got = stats.direct_standardize([10_000_000], [1e9], [1.0])
    assert (got.lower, got.upper) == pytest.approx((999.3802996884268, 1000.6199897731498), rel=1e-11)


@pytest.mark.parametrize("x", [2.0, 20.0])  # the series, then the continued fraction
def test_a_sum_that_does_not_converge_is_refused(x: float, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stats, "_MAX_ITER", 2)
    with pytest.raises(stats.StatsError, match="full precision"):
        stats.gamma_cdf(x, 5.0)
