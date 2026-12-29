"""Optical margin, bank-isolated skew, and KP4 RS-FEC(544,514) math helpers."""

from __future__ import annotations

import math
import statistics

from .models import (
    BankMetrics,
    EnvThresholds,
    FECPolicy,
    LaneMargin,
    PhysicsSummary,
    PortTelemetry,
    ThresholdBand,
    TransceiverProfile,
)

RS544_N = 544
RS544_K = 514
RS544_T = (RS544_N - RS544_K) // 2  # 15 symbols
RS544_SYMBOL_BITS = 10


def rs544_cw_fail_prob(pre_fec_ber: float) -> float:
    """Compute i.i.d. codeword failure probability for IEEE 802.3 RS-FEC(544,514).

    Uses a 10-bit symbol error probability ``p_s = 1 - (1 - p)^10`` and sums the
    binomial tail ``P(K > 15)`` for ``K ~ Binomial(544, p_s)`` in log space.

    Caveat: Real PAM4 receivers using 1-tap decision-feedback equalization (DFE)
    exhibit bursty error propagation, so empirical post-FEC frame error rates can
    exceed this i.i.d. lower bound by orders of magnitude at the same pre-FEC BER.
    """
    if not math.isfinite(pre_fec_ber) or pre_fec_ber < 0.0 or pre_fec_ber > 1.0:
        raise ValueError(f"pre_fec_ber must be finite and within [0, 1], got {pre_fec_ber!r}")
    if pre_fec_ber == 0.0:
        return 0.0
    if pre_fec_ber == 1.0:
        return 1.0

    p_sym = -math.expm1(RS544_SYMBOL_BITS * math.log1p(-pre_fec_ber))
    if p_sym <= 0.0:
        return 0.0
    if p_sym >= 1.0:
        return 1.0

    log_p = math.log(p_sym)
    log_q = math.log1p(-p_sym)
    log_n_fact = math.lgamma(RS544_N + 1)

    def _log_pmf(k: int) -> float:
        return (
            log_n_fact
            - math.lgamma(k + 1)
            - math.lgamma(RS544_N - k + 1)
            + k * log_p
            + (RS544_N - k) * log_q
        )

    expected = RS544_N * p_sym
    if expected < RS544_T:
        terms = [math.exp(_log_pmf(k)) for k in range(RS544_T + 1, RS544_N + 1)]
        return min(1.0, max(0.0, math.fsum(terms)))

    cdf_ok = math.fsum(math.exp(_log_pmf(k)) for k in range(RS544_T + 1))
    return min(1.0, max(0.0, 1.0 - cdf_ok))


def fec_headroom(
    pre_fec_ber: float | None, cliff_ber: float
) -> tuple[float | None, float | None]:
    """Return ``(headroom_decades, cliff_ratio)`` relative to the KP4 pre-FEC cliff."""
    if pre_fec_ber is None or pre_fec_ber <= 0.0:
        return (None, None)
    ratio = cliff_ber / pre_fec_ber
    return (math.log10(ratio), ratio)


def effective_env_thresholds(
    telemetry: PortTelemetry, defaults: EnvThresholds
) -> tuple[EnvThresholds, str]:
    """Merge module-embedded environmental DOM thresholds over profile defaults."""
    ov = telemetry.overrides
    if ov is None or (ov.temp_c is None and ov.vcc_v is None):
        return (defaults, "profile")
    temp = ov.temp_c if ov.temp_c is not None else defaults.temp_c
    vcc = ov.vcc_v if ov.vcc_v is not None else defaults.vcc_v
    source = "module_override" if (ov.temp_c is not None and ov.vcc_v is not None) else "mixed"
    return (EnvThresholds(temp_c=temp, vcc_v=vcc), source)


def effective_optical_thresholds(
    telemetry: PortTelemetry, profile: TransceiverProfile
) -> tuple[ThresholdBand, ThresholdBand, ThresholdBand, str]:
    """Return active (rx, tx, bias, source) threshold bands for a port."""
    ov = telemetry.overrides
    if ov is None or (ov.rx_dbm is None and ov.tx_dbm is None and ov.bias_ma is None):
        return (profile.rx_dbm, profile.tx_dbm, profile.bias_ma, "profile")
    rx = ov.rx_dbm if ov.rx_dbm is not None else profile.rx_dbm
    tx = ov.tx_dbm if ov.tx_dbm is not None else profile.tx_dbm
    bias = ov.bias_ma if ov.bias_ma is not None else profile.bias_ma
    all_overridden = (
        ov.rx_dbm is not None and ov.tx_dbm is not None and ov.bias_ma is not None
    )
    return (rx, tx, bias, "module_override" if all_overridden else "mixed")


def compute_physics(
    telemetry: PortTelemetry,
    profile: TransceiverProfile,
    env_defaults: EnvThresholds,
    policy: FECPolicy,
) -> PhysicsSummary:
    """Compute per-lane margins, per-bank skew/spread, overdrive, and KP4 metrics."""
    _env_bands, env_source = effective_env_thresholds(telemetry, env_defaults)
    if telemetry.temperature_c is None and telemetry.voltage_v is None:
        env_source = "none"

    lane_margins: list[LaneMargin] = []
    overdrive_lanes: list[int] = []
    banks: list[BankMetrics] = []

    if telemetry.has_dom and telemetry.lanes:
        rx_band, tx_band, bias_band, optical_source = effective_optical_thresholds(
            telemetry, profile
        )

        for lane in telemetry.lanes:
            bank_index = (lane.lane - 1) // profile.bank_size
            overdrive = (not lane.is_los) and (lane.rx_dbm > profile.rx_damage_dbm)
            if overdrive:
                overdrive_lanes.append(lane.lane)

            lane_margins.append(
                LaneMargin(
                    lane=lane.lane,
                    bank_index=bank_index,
                    rx_dbm=lane.rx_dbm,
                    rx_margin_to_lw_db=round(lane.rx_dbm - rx_band.low_warn, 4),
                    rx_margin_to_la_db=round(lane.rx_dbm - rx_band.low_alarm, 4),
                    tx_dbm=lane.tx_dbm,
                    tx_margin_to_lw_db=round(lane.tx_dbm - tx_band.low_warn, 4),
                    bias_ma=lane.tx_bias_ma,
                    is_los=lane.is_los,
                    rx_below_lw=lane.is_los or (lane.rx_dbm < rx_band.low_warn),
                    rx_below_la=lane.is_los or (lane.rx_dbm < rx_band.low_alarm),
                    rx_above_hw=(not lane.is_los) and (lane.rx_dbm > rx_band.high_warn),
                    rx_above_ha=(not lane.is_los) and (lane.rx_dbm > rx_band.high_alarm),
                    rx_overdrive_damage_risk=overdrive,
                    tx_below_lw=lane.tx_dbm < tx_band.low_warn,
                    tx_below_la=lane.tx_dbm < tx_band.low_alarm,
                    bias_low=lane.tx_bias_ma < bias_band.low_warn,
                    bias_high_warn=lane.tx_bias_ma >= bias_band.high_warn,
                    bias_high_alarm=lane.tx_bias_ma >= bias_band.high_alarm,
                )
            )

        num_banks = profile.lane_count // profile.bank_size
        for b_idx in range(num_banks):
            b_margins = [lm for lm in lane_margins if lm.bank_index == b_idx]
            if not b_margins:
                continue
            rx_vals = [lm.rx_dbm for lm in b_margins]
            non_los_rx = [lm.rx_dbm for lm in b_margins if not lm.is_los]
            min_rx = min(rx_vals)
            max_rx = max(rx_vals)
            if not non_los_rx:
                skew: float | None = None
                spread: float | None = None
                med_rx: float | None = None
            else:
                skew = round(max_rx - min_rx, 4)
                spread = skew
                med_rx = round(float(statistics.median(non_los_rx)), 4)

            banks.append(
                BankMetrics(
                    bank_index=b_idx,
                    lanes=tuple(lm.lane for lm in b_margins),
                    rx_skew_db=skew,
                    rx_spread_db=spread,
                    min_rx_dbm=min_rx,
                    max_rx_dbm=max_rx,
                    median_rx_dbm=med_rx,
                    median_tx_dbm=round(
                        float(statistics.median([lm.tx_dbm for lm in b_margins])), 4
                    ),
                    median_bias_ma=round(
                        float(statistics.median([lm.bias_ma for lm in b_margins])), 4
                    ),
                    los_lanes=tuple(lm.lane for lm in b_margins if lm.is_los),
                    below_lw_lanes=tuple(lm.lane for lm in b_margins if lm.rx_below_lw),
                )
            )
    else:
        optical_source = "none"

    pre_fec_ber = telemetry.fec.raw_pre_fec_ber
    cw_fail = rs544_cw_fail_prob(pre_fec_ber) if pre_fec_ber is not None else None
    headroom_dec, cliff_ratio = fec_headroom(pre_fec_ber, policy.pre_fec_ber_cliff)

    return PhysicsSummary(
        lane_margins=tuple(lane_margins),
        banks=tuple(banks),
        overdrive_lanes=tuple(overdrive_lanes),
        rs544_cw_fail_prob=cw_fail,
        fec_headroom_decades=headroom_dec,
        fec_cliff_ratio=cliff_ratio,
        cliff_ber=policy.pre_fec_ber_cliff,
        env_source=env_source,
        optical_source=optical_source,
    )
