from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from scipy.stats import norm

from nimbus_bot.core.exceptions import ModelError

DriftMode = Literal["high", "low"]


@dataclass(frozen=True, slots=True)
class GaussianDriftParams:
    """
    Parameters for the localized Gaussian drift on terminal daily temperature.

    Defaults are chosen so the SDD reference case is near the documented output:
    current 72°F, forecast high 76°F, threshold >75°F, ~6 hours left → P≈0.85.
    """

    day_length_hours: float = 18.0
    drift_cap: float = 2.0
    sigma_base_f: float = 0.94
    sigma_hours_coeff: float = 0.015


def terminal_temperature_mean(
    *,
    current_temp_f: float,
    forecast_terminal_f: float,
    hours_to_resolution: float,
    mode: DriftMode,
    params: GaussianDriftParams | None = None,
) -> float:
    """
    Mean of the terminal daily statistic (high or low) under a simple drift model.

    For highs, the realized terminal high cannot be below the current reading; we
    blend from ``current_temp_f`` toward ``forecast_terminal_f`` as resolution
    approaches. Lows are symmetric using ``min`` instead of ``max``.
    """
    p = params or GaussianDriftParams()
    if p.day_length_hours <= 0:
        raise ModelError("day_length_hours must be positive")
    if p.drift_cap <= 0:
        raise ModelError("drift_cap must be positive")

    h = max(0.0, hours_to_resolution)
    progress = min(1.0, max(0.0, 1.0 - (h / p.day_length_hours)))
    factor = min(1.0, p.drift_cap * progress)

    if mode == "high":
        anchor = max(float(forecast_terminal_f), float(current_temp_f))
        return float(current_temp_f) + (anchor - float(current_temp_f)) * factor

    anchor = min(float(forecast_terminal_f), float(current_temp_f))
    return float(current_temp_f) + (anchor - float(current_temp_f)) * factor


def terminal_temperature_sigma(
    *,
    hours_to_resolution: float,
    params: GaussianDriftParams | None = None,
) -> float:
    """Forecast uncertainty grows with the horizon to local resolution."""
    p = params or GaussianDriftParams()
    if p.sigma_base_f <= 0:
        raise ModelError("sigma_base_f must be positive")
    if p.sigma_hours_coeff < 0:
        raise ModelError("sigma_hours_coeff must be non-negative")
    h = max(0.0, hours_to_resolution)
    return float(p.sigma_base_f + p.sigma_hours_coeff * math.sqrt(h))


def p_true_daily_high_threshold(
    *,
    current_temp_f: float,
    forecast_high_f: float,
    threshold_f: float,
    strict_above: bool,
    hours_to_resolution: float,
    params: GaussianDriftParams | None = None,
) -> float:
    """
    Gaussian approximation to P(daily high satisfies the YES contract).

    ``strict_above=True`` encodes a ``>`` style threshold (strict inequality in the
    rules text). ``False`` encodes ``<`` on the high (unusual); most high markets use
    ``True`` for ``greater than`` YES legs.
    """
    mu = terminal_temperature_mean(
        current_temp_f=current_temp_f,
        forecast_terminal_f=forecast_high_f,
        hours_to_resolution=hours_to_resolution,
        mode="high",
        params=params,
    )
    sigma = terminal_temperature_sigma(
        hours_to_resolution=hours_to_resolution, params=params
    )
    return _gaussian_threshold_probability(
        mu=mu,
        sigma=sigma,
        threshold_f=threshold_f,
        strict_above=strict_above,
    )


def p_true_daily_low_threshold(
    *,
    current_temp_f: float,
    forecast_low_f: float,
    threshold_f: float,
    strict_below: bool,
    hours_to_resolution: float,
    params: GaussianDriftParams | None = None,
) -> float:
    """
    Gaussian approximation to P(daily low satisfies the YES contract).

    ``strict_below=True`` means the YES leg pays on a strict ``less than`` rule
    versus the threshold (``P(low < K)``). ``strict_below=False`` targets the
    complementary ``greater than`` tail on the low statistic.
    """
    mu = terminal_temperature_mean(
        current_temp_f=current_temp_f,
        forecast_terminal_f=forecast_low_f,
        hours_to_resolution=hours_to_resolution,
        mode="low",
        params=params,
    )
    sigma = terminal_temperature_sigma(
        hours_to_resolution=hours_to_resolution, params=params
    )
    return _gaussian_threshold_probability(
        mu=mu,
        sigma=sigma,
        threshold_f=threshold_f,
        strict_above=not strict_below,
    )


def _gaussian_threshold_probability(
    *,
    mu: float,
    sigma: float,
    threshold_f: float,
    strict_above: bool,
) -> float:
    if sigma <= 0 or not math.isfinite(sigma):
        raise ModelError("sigma must be finite and positive")
    if not all(math.isfinite(x) for x in (mu, threshold_f)):
        raise ModelError("mu and threshold must be finite")

    z = (threshold_f - mu) / sigma
    cdf = float(norm.cdf(z))
    if strict_above:
        p = 1.0 - cdf
    else:
        p = cdf
    return float(min(1.0, max(0.0, p)))
