import math
import random

from app.market.price_model import ModelPoint, PriceModelParams, estimate_with_model, fit_price_model
from app.models.market import MarketConfidence

REFERENCE_YEAR = 2026


def _true_price(year: int, mileage_km: int, fuel: str, transmission: str) -> float:
    """A made-up depreciation curve: -9% a year, -0.25 per log-thousand-km, diesel +5%,
    automatic +8%."""
    log_price = (
        math.log(30_000)
        - 0.09 * (REFERENCE_YEAR - year)
        - 0.25 * math.log1p(mileage_km / 1000)
        + (0.05 if fuel == "diesel" else 0.0)
        + (0.08 if transmission == "automatic" else 0.0)
    )
    return math.exp(log_price)


def _points(n: int, *, seed: int = 1, noise: float = 0.05, weight: float = 1.0) -> list[ModelPoint]:
    rng = random.Random(seed)
    points = []
    for _ in range(n):
        year = rng.randint(2012, 2022)
        mileage = rng.randint(20_000, 300_000)
        fuel = rng.choice(["diesel", "diesel", "petrol"])
        transmission = rng.choice(["manual", "automatic"])
        price = _true_price(year, mileage, fuel, transmission) * math.exp(rng.gauss(0, noise))
        points.append(ModelPoint(year, mileage, round(price), fuel, transmission, weight))
    return points


def _estimate(params: PriceModelParams, **overrides):
    kwargs = dict(
        production_year=2018,
        mileage_km=150_000,
        fuel_type="diesel",
        transmission="automatic",
        high_dispersion_ratio=0.25,
    )
    kwargs.update(overrides)
    return estimate_with_model(params, **kwargs)


def test_fit_recovers_the_curve_within_a_few_percent():
    params = fit_price_model(_points(300), reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None

    estimate = _estimate(params)
    assert estimate is not None
    expected = _true_price(2018, 150_000, "diesel", "automatic")
    assert abs(estimate.estimated_price - expected) / expected < 0.03
    assert estimate.price_low < estimate.estimated_price < estimate.price_high
    assert estimate.confidence == MarketConfidence.HIGH


def test_fit_survives_outliers():
    points = _points(200)
    # A handful of typos / damaged cars at a fraction of the price.
    points += [ModelPoint(2018, 150_000, 1_500, "diesel", "automatic", 1.0) for _ in range(8)]
    params = fit_price_model(points, reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert params.fitted_points <= 200

    estimate = _estimate(params)
    expected = _true_price(2018, 150_000, "diesel", "automatic")
    assert abs(estimate.estimated_price - expected) / expected < 0.05


def test_too_few_points_or_years_gives_no_model():
    assert fit_price_model(_points(20), reference_year=REFERENCE_YEAR, min_sample_size=30) is None

    one_year = [ModelPoint(2018, 100_000 + i * 1_000, 10_000 + i * 10, "diesel", "manual", 1.0) for i in range(50)]
    assert fit_price_model(one_year, reference_year=REFERENCE_YEAR, min_sample_size=30) is None


def test_no_estimate_outside_the_fitted_range_or_for_an_unseen_level():
    params = fit_price_model(_points(300), reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None

    assert _estimate(params, production_year=2005) is None
    assert _estimate(params, mileage_km=600_000) is None
    assert _estimate(params, fuel_type="electric") is None


def test_rare_level_is_pooled_and_downgraded():
    points = _points(300)
    lpg_price = round(_true_price(2018, 150_000, "lpg", "manual"))
    points += [ModelPoint(2018, 150_000, lpg_price, "lpg", "manual", 1.0) for _ in range(3)]
    params = fit_price_model(points, reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert "lpg" in params.fuel_pooled

    pooled = _estimate(params, fuel_type="lpg")
    regular = _estimate(params, fuel_type="diesel")
    assert pooled is not None and regular is not None
    assert regular.confidence == MarketConfidence.HIGH
    assert pooled.confidence == MarketConfidence.MEDIUM


def test_confidence_tiers_follow_fitted_points():
    params = fit_price_model(_points(40), reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert _estimate(params).confidence == MarketConfidence.LOW

    params = fit_price_model(_points(90), reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert _estimate(params).confidence == MarketConfidence.MEDIUM


def test_params_round_trip_through_json():
    params = fit_price_model(_points(100), reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert PriceModelParams.from_json(params.to_json()) == params


def test_none_fuel_is_a_level_of_its_own():
    points = [
        ModelPoint(p.production_year, p.mileage_km, p.price, None if i % 3 == 0 else p.fuel_type, p.transmission, 1.0)
        for i, p in enumerate(_points(300))
    ]
    params = fit_price_model(points, reference_year=REFERENCE_YEAR, min_sample_size=30)
    assert params is not None
    assert _estimate(params, fuel_type=None) is not None
