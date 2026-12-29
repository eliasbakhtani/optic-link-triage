"""Non-short-circuit fault evaluation engine and rack priority-queue scorer."""

from __future__ import annotations

import math
from dataclasses import replace
from pathlib import Path

from .models import (
    AnnotationValue,
    DetectorMatch,
    FECPolicy,
    PhysicsSummary,
    PortTelemetry,
    PortVerdict,
    ProfileBundle,
    RackQueueReport,
)
from .parsers import TelemetryParseError, parse_telemetry_file
from .physics import compute_physics, effective_env_thresholds

EXIT_PASS = 0
EXIT_ACTION = 10
EXIT_ESCALATE = 20

_BASE_SEVERITY_SCORE = {
    "PASS": 0.0,
    "WARN": 25.0,
    "CRITICAL": 55.0,
    "ESCALATE_HUMAN": 60.0,
}

_DOWN_STATES = frozenset(
    {
        "DOWN",
        "DISABLE",
        "DISABLED",
        "LINKDOWN",
        "NO_CARRIER",
        "POLLING",
        "NOT_PRESENT",
        "ERRDISABLED",
        "ADMIN_DOWN",
        "OFFLINE",
    }
)
_SUPPORTED_CAPTURE_EXTS = frozenset({".txt", ".log", ".dom"})


def _has_adjacent_pair(lanes: tuple[int, ...]) -> bool:
    if len(lanes) < 2:
        return False
    ordered = sorted(lanes)
    return any(b - a == 1 for a, b in zip(ordered, ordered[1:], strict=False))


def _uncorrectable_delta(telemetry: PortTelemetry | None) -> int:
    if telemetry is None:
        return 0
    if telemetry.fec.delta_uncorrectable_cw is not None:
        return telemetry.fec.delta_uncorrectable_cw
    return telemetry.fec.uncorrectable_cw or 0


def _compute_priority_score(
    status: str,
    telemetry: PortTelemetry | None,
    physics: PhysicsSummary | None,
    policy: FECPolicy,
) -> tuple[float, bool, int]:
    if telemetry is None or physics is None:
        base = _BASE_SEVERITY_SCORE[status]
        esc_bonus = 5.0 if status == "ESCALATE_HUMAN" else 0.0
        return (min(100.0, max(0.0, round(base + esc_bonus, 2))), False, 0)

    all_los = bool(physics.lane_margins) and all(lm.is_los for lm in physics.lane_margins)
    is_link_down = all_los or (telemetry.link_state.upper() in _DOWN_STATES)
    ucw_delta = _uncorrectable_delta(telemetry)

    if status == "PASS":
        return (0.0, is_link_down, ucw_delta)

    base = _BASE_SEVERITY_SCORE[status]
    fec = telemetry.fec
    eff_err = fec.effective_physical_errors or 0
    mac_err = (fec.fcs_errors or 0) + (fec.align_errors or 0) + (fec.symbol_errors or 0)
    raw_ber = fec.raw_pre_fec_ber

    fec_penalty = 0.0
    if ucw_delta > 0 or eff_err > 0 or mac_err > 0:
        total_err = ucw_delta + eff_err + mac_err
        fec_penalty += min(15.0, 10.0 + min(5.0, math.log10(1 + total_err) * 2.5))
    if fec.sync_lost_lanes:
        fec_penalty += 20.0
    if raw_ber is not None:
        if raw_ber >= policy.pre_fec_ber_cliff:
            fec_penalty += 20.0
        elif raw_ber >= policy.pre_fec_ber_critical:
            fec_penalty += 12.0
        elif raw_ber >= policy.pre_fec_ber_warn:
            fec_penalty += 6.0
    fec_penalty = min(20.0, fec_penalty)

    any_los = any(lm.is_los for lm in physics.lane_margins)
    if is_link_down:
        los_or_down_penalty = 10.0
    elif any_los or fec.sync_lost_lanes:
        los_or_down_penalty = 5.0
    else:
        los_or_down_penalty = 0.0

    flaps = fec.flap_count or 0
    flap_penalty = min(5.0, float(flaps) * 1.25)

    lane_count = len(telemetry.lanes) or len(fec.per_lane_pre_fec_ber)
    blast_radius = min(5.0, 5.0 * (lane_count / 8.0))
    esc_bonus = 5.0 if status == "ESCALATE_HUMAN" else 0.0

    score = base + fec_penalty + los_or_down_penalty + flap_penalty + blast_radius + esc_bonus
    return (min(100.0, max(0.0, round(score, 2))), is_link_down, ucw_delta)


def _run_detectors(
    telemetry: PortTelemetry,
    physics: PhysicsSummary,
    bundle: ProfileBundle,
) -> list[DetectorMatch]:
    policy = bundle.fec_policy
    env_bands, _ = effective_env_thresholds(telemetry, bundle.env_defaults)
    margins = physics.lane_margins
    matches: list[DetectorMatch] = []

    temp_nominal = (
        True
        if telemetry.temperature_c is None
        else env_bands.temp_c.low_warn < telemetry.temperature_c < env_bands.temp_c.high_warn
    )
    vcc_nominal = (
        True
        if telemetry.voltage_v is None
        else env_bands.vcc_v.low_warn < telemetry.voltage_v < env_bands.vcc_v.high_warn
    )
    env_nominal = temp_nominal and vcc_nominal
    degraded_laser_lanes: list[int] = []

    if telemetry.has_dom and margins:
        local_tx_nominal = all(
            (not lm.tx_below_lw) and (not lm.bias_high_warn) and (not lm.bias_low)
            for lm in margins
        )

        all_rx_los = all(lm.is_los for lm in margins)
        all_tx_dark = all(lm.tx_below_la and lm.bias_low for lm in margins)
        covered_rx_banks: set[int] = set()

        # 1. All-lane Rx LOS (trunk fiber / remote Tx vs local Tx disabled/unseated).
        if all_rx_los:
            covered_rx_banks.update(b.bank_index for b in physics.banks)
            if all_tx_dark:
                matches.append(
                    DetectorMatch(
                        detector="all_lane_los_local_tx_down",
                        fault_group="local_tx_disabled",
                        action="CHECK_TX_ENABLE_AND_RESEAT_MODULE",
                        severity="CRITICAL",
                        confidence=0.90,
                        evidence=(
                            f"all {len(margins)} Rx lanes at LOS (-40.0 dBm floor)",
                            "all local Tx lanes below low alarm with low bias current",
                        ),
                    )
                )
            else:
                conf = 0.92 if local_tx_nominal else 0.75
                matches.append(
                    DetectorMatch(
                        detector="all_lane_los_trunk",
                        fault_group="trunk_los",
                        action="INSPECT_TRUNK_FIBER_OR_REMOTE_TX",
                        severity="CRITICAL",
                        confidence=conf,
                        evidence=(
                            f"all {len(margins)} Rx lanes at LOS (-40.0 dBm floor)",
                            (
                                "local Tx power and bias nominal across all lanes"
                                if local_tx_nominal
                                else (
                                    "local Tx or bias not fully nominal; "
                                    "review alongside laser checks"
                                )
                            ),
                        ),
                    )
                )

        # 2. Rx overdrive safety check and high-power warning/alarm.
        if physics.overdrive_lanes:
            lane_list = ",".join(str(x) for x in physics.overdrive_lanes)
            profile = bundle.profiles[telemetry.profile_name]
            matches.append(
                DetectorMatch(
                    detector="rx_overdrive_damage_risk",
                    fault_group="rx_overdrive",
                    action="ATTENUATE_OR_DISCONNECT_RX_IMMEDIATELY",
                    severity="CRITICAL",
                    confidence=0.96,
                    evidence=(
                        f"Rx power exceeds damage limit ({profile.rx_damage_dbm:+.1f} dBm) "
                        f"on lane(s) {lane_list}",
                    ),
                    annotations=(("rx_overdrive_damage_risk", True),),
                )
            )
        else:
            high_rx_lanes = [lm for lm in margins if lm.rx_above_hw or lm.rx_above_ha]
            if high_rx_lanes:
                any_ha = any(lm.rx_above_ha for lm in high_rx_lanes)
                lane_list = ",".join(str(lm.lane) for lm in high_rx_lanes)
                matches.append(
                    DetectorMatch(
                        detector="rx_high_power_alarm" if any_ha else "rx_high_power_warn",
                        fault_group="rx_high_power",
                        action="CHECK_OPTICAL_POWER_AND_ATTENUATION",
                        severity="CRITICAL" if any_ha else "WARN",
                        confidence=0.88 if any_ha else 0.80,
                        evidence=(
                            f"Rx power above high {'alarm' if any_ha else 'warning'} "
                            f"on lane(s) {lane_list}",
                        ),
                    )
                )

        # 3 & 4. Per-bank optical fiber fault detectors (isolated banks for 800G-2xFR4).
        margins_by_bank: dict[int, list] = {}
        for lm in margins:
            margins_by_bank.setdefault(lm.bank_index, []).append(lm)

        for bank in physics.banks:
            b_margins = margins_by_bank[bank.bank_index]
            if bank.rx_skew_db is None or bank.rx_spread_db is None:
                continue

            # 3. Single / subset lane dirty MPO fault.
            if bank.rx_skew_db > policy.lane_skew_db_threshold and bank.below_lw_lanes:
                nominal_siblings = [lm for lm in b_margins if not lm.rx_below_lw]
                sib_fraction = len(nominal_siblings) / len(b_margins)
                sib_rx = [lm.rx_dbm for lm in nominal_siblings]
                sib_spread = (max(sib_rx) - min(sib_rx)) if sib_rx else float("inf")
                if sib_fraction >= policy.sibling_nominal_fraction and (
                    sib_spread <= policy.sibling_nominal_spread_db
                ):
                    covered_rx_banks.add(bank.bank_index)
                    edge_cluster = _has_adjacent_pair(bank.below_lw_lanes)
                    any_la_or_los = any(
                        lm.rx_below_la or lm.is_los
                        for lm in b_margins
                        if lm.lane in bank.below_lw_lanes
                    )
                    lane_str = ",".join(str(x) for x in bank.below_lw_lanes)
                    conf = 0.90 if (env_nominal and local_tx_nominal) else 0.70
                    matches.append(
                        DetectorMatch(
                            detector="single_lane_fiber_fault",
                            fault_group="single_lane_fiber_fault",
                            action="CLEAN_OR_REPLACE_MPO_PATCH_LANE",
                            severity="CRITICAL" if any_la_or_los else "WARN",
                            confidence=conf,
                            evidence=(
                                f"bank {bank.bank_index} (lanes {bank.lanes[0]}-{bank.lanes[-1]}) "
                                f"Rx skew {bank.rx_skew_db:.2f} dB > "
                                f"{policy.lane_skew_db_threshold:.1f} dB",
                                f"affected lane(s) {lane_str}; "
                                f"{len(nominal_siblings)}/{len(b_margins)} "
                                f"siblings within {sib_spread:.2f} dB",
                            ),
                            annotations=(("mpo_edge_cluster", edge_cluster),),
                        )
                    )

            # 4. Uniform trunk / patch-panel attenuation.
            if len(bank.below_lw_lanes) == len(b_margins) and (
                bank.rx_spread_db <= policy.uniform_spread_max_db
            ):
                covered_rx_banks.add(bank.bank_index)
                any_la = any(lm.rx_below_la for lm in b_margins)
                conf = 0.88 if (env_nominal and local_tx_nominal) else 0.68
                matches.append(
                    DetectorMatch(
                        detector="uniform_path_attenuation",
                        fault_group="uniform_path_attenuation",
                        action="TEST_TRUNK_AND_PATCH_PANEL_LOSS",
                        severity="CRITICAL" if any_la else "WARN",
                        confidence=conf,
                        evidence=(
                            f"bank {bank.bank_index} (lanes {bank.lanes[0]}-{bank.lanes[-1]}) "
                            f"all lanes below low warn "
                            f"({bank.min_rx_dbm:.2f}..{bank.max_rx_dbm:.2f} dBm)",
                            f"uniform bank spread {bank.rx_spread_db:.2f} dB <= "
                            f"{policy.uniform_spread_max_db:.1f} dB",
                        ),
                    )
                )

        # 4b. Fallback for partial-bank or skewed multi-lane Rx degradation (no silent PASS).
        for bank in physics.banks:
            if bank.bank_index in covered_rx_banks:
                continue
            b_margins = margins_by_bank[bank.bank_index]
            low_lanes = [lm for lm in b_margins if lm.is_los or lm.rx_below_la or lm.rx_below_lw]
            if low_lanes:
                any_crit = any(lm.is_los or lm.rx_below_la for lm in low_lanes)
                lane_str = ",".join(str(lm.lane) for lm in low_lanes)
                spread_txt = (
                    f"{bank.rx_spread_db:.2f} dB" if bank.rx_spread_db is not None else "all-LOS"
                )
                matches.append(
                    DetectorMatch(
                        detector="multi_lane_rx_degradation",
                        fault_group="multi_lane_rx_degradation",
                        action="INSPECT_MPO_AND_TRUNK_MULTI_LANE_LOSS",
                        severity="CRITICAL" if any_crit else "WARN",
                        confidence=0.80,
                        evidence=(
                            f"bank {bank.bank_index} (lanes {bank.lanes[0]}-{bank.lanes[-1]}) "
                            f"{len(low_lanes)}/{len(b_margins)} lanes below Rx warn/alarm/LOS "
                            f"(lanes {lane_str}; spread {spread_txt})",
                        ),
                    )
                )

        # 5. Local laser degradation (bias drift + low Tx, or standalone Tx LA / bias HA).
        degraded_critical = False
        for bank in physics.banks:
            b_margins = margins_by_bank[bank.bank_index]
            for lm in b_margins:
                high_bias = lm.bias_high_warn or (
                    bank.median_bias_ma > 0.0
                    and lm.bias_ma >= policy.bias_drift_ratio * bank.median_bias_ma
                )
                low_tx = lm.tx_below_lw or (
                    lm.tx_dbm <= bank.median_tx_dbm - policy.tx_drop_from_median_db
                )
                standalone_tx_alarm = lm.tx_below_la and not (all_rx_los and all_tx_dark)
                standalone_bias_alarm = lm.bias_high_alarm
                if (high_bias and low_tx) or standalone_tx_alarm or standalone_bias_alarm:
                    degraded_laser_lanes.append(lm.lane)
                    if lm.bias_high_alarm or lm.tx_below_la:
                        degraded_critical = True

        if degraded_laser_lanes:
            lane_str = ",".join(str(x) for x in degraded_laser_lanes)
            matches.append(
                DetectorMatch(
                    detector="local_laser_degradation",
                    fault_group="local_laser_degradation",
                    action="REPLACE_LOCAL_TRANSCEIVER",
                    severity="CRITICAL" if degraded_critical else "WARN",
                    confidence=0.91,
                    evidence=(
                        f"local laser bias/Tx anomaly on lane(s) {lane_str}",
                    ),
                    annotations=(("requires_swap_confirmation", True),),
                )
            )

    # 6. Module thermal faults (overheat suppressed only when laser degradation fired; low temp).
    if telemetry.temperature_c is not None:
        if telemetry.temperature_c >= env_bands.temp_c.high_alarm and not degraded_laser_lanes:
            matches.append(
                DetectorMatch(
                    detector="module_thermal_overheat",
                    fault_group="module_thermal_overheat",
                    action="CHECK_CHASSIS_COOLING_AND_AIRFLOW",
                    severity="CRITICAL",
                    confidence=0.87,
                    evidence=(
                        f"module temperature {telemetry.temperature_c:.2f} C >= "
                        f"high alarm {env_bands.temp_c.high_alarm:.2f} C",
                    ),
                )
            )
        elif telemetry.temperature_c <= env_bands.temp_c.low_alarm:
            matches.append(
                DetectorMatch(
                    detector="module_temp_low",
                    fault_group="module_temp_low",
                    action="CHECK_CHASSIS_AMBIENT_AND_THERMAL_CONTROL",
                    severity="CRITICAL",
                    confidence=0.87,
                    evidence=(
                        f"module temperature {telemetry.temperature_c:.2f} C <= "
                        f"low alarm {env_bands.temp_c.low_alarm:.2f} C",
                    ),
                )
            )
        elif telemetry.temperature_c <= env_bands.temp_c.low_warn:
            matches.append(
                DetectorMatch(
                    detector="module_temp_low",
                    fault_group="module_temp_low",
                    action="CHECK_CHASSIS_AMBIENT_AND_THERMAL_CONTROL",
                    severity="WARN",
                    confidence=0.78,
                    evidence=(
                        f"module temperature {telemetry.temperature_c:.2f} C <= "
                        f"low warning {env_bands.temp_c.low_warn:.2f} C",
                    ),
                )
            )

    # 7. Supply voltage rail out of range.
    if telemetry.voltage_v is not None and (
        telemetry.voltage_v <= env_bands.vcc_v.low_alarm
        or telemetry.voltage_v >= env_bands.vcc_v.high_alarm
    ):
        matches.append(
            DetectorMatch(
                detector="vcc_out_of_range",
                fault_group="vcc_out_of_range",
                action="INSPECT_HOST_PORT_POWER_RAIL",
                severity="CRITICAL",
                confidence=0.88,
                evidence=(
                    f"module Vcc {telemetry.voltage_v:.4f} V outside alarm band "
                    f"[{env_bands.vcc_v.low_alarm:.3f}, {env_bands.vcc_v.high_alarm:.3f}] V",
                ),
            )
        )

    # 8. PRBS lane sync loss and KP4 Pre-FEC BER cliff / uncorrectable CWs / flaps / MAC errors.
    fec = telemetry.fec
    if fec.sync_lost_lanes:
        unsynced_str = ",".join(str(x) for x in fec.sync_lost_lanes)
        matches.append(
            DetectorMatch(
                detector="prbs_lane_sync_loss",
                fault_group="fec_ber_cliff",
                action="ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS",
                severity="CRITICAL",
                confidence=0.94,
                evidence=(
                    f"PRBS lane sync loss on lane(s) {unsynced_str}; "
                    "printed 0.0 BER invalidated for unsynced lane(s)",
                ),
            )
        )

    ber = fec.raw_pre_fec_ber
    eff_ber = fec.effective_ber or 0.0
    eff_err = fec.effective_physical_errors or 0
    ucw_delta = _uncorrectable_delta(telemetry)
    flaps = fec.flap_count or 0
    fcs_err = fec.fcs_errors or 0
    align_err = fec.align_errors or 0
    symbol_err = fec.symbol_errors or 0

    fec_crit_reasons: list[str] = []
    if ber is not None and ber >= policy.pre_fec_ber_critical:
        fec_crit_reasons.append(
            f"raw pre-FEC BER {ber:.2e} >= critical {policy.pre_fec_ber_critical:.1e}"
        )
    if ucw_delta > 0:
        fec_crit_reasons.append(f"uncorrectable codeword delta {ucw_delta} > 0")
    if eff_err > 0:
        fec_crit_reasons.append(f"effective physical errors {eff_err} > 0")
    if eff_ber > 0.0:
        fec_crit_reasons.append(f"effective BER {eff_ber:.2e} > 0")
    if flaps >= policy.flap_threshold:
        fec_crit_reasons.append(f"link flap count {flaps} >= threshold {policy.flap_threshold}")

    mac_reasons: list[str] = []
    if fcs_err > 0:
        mac_reasons.append(f"FCS errors {fcs_err}")
    if symbol_err > 0:
        mac_reasons.append(f"symbol errors {symbol_err}")
    if align_err > 0:
        mac_reasons.append(f"align errors {align_err}")

    sample_spike_note: str | None = None
    is_transient_spike = False
    if fec.ber_sample_count > 1 and ber is not None:
        if fec.peak_sample_index is not None and fec.latest_pre_fec_ber is not None:
            sample_spike_note = (
                f"peak_ber={ber:.2e} in sample {fec.peak_sample_index}/{fec.ber_sample_count} "
                f"(latest={fec.latest_pre_fec_ber:.2e})"
            )
        elif fec.peak_sample_index is not None:
            sample_spike_note = (
                f"peak_ber={ber:.2e} in sample {fec.peak_sample_index}/{fec.ber_sample_count}"
            )
        if fec.latest_pre_fec_ber is not None and ber >= policy.pre_fec_ber_warn:
            crossed_crit = (
                ber >= policy.pre_fec_ber_critical
                and fec.latest_pre_fec_ber < policy.pre_fec_ber_critical
            )
            crossed_warn = fec.latest_pre_fec_ber < policy.pre_fec_ber_warn
            significant_decay = (
                fec.latest_pre_fec_ber > 0.0 and ber >= 2.0 * fec.latest_pre_fec_ber
            )
            is_transient_spike = crossed_crit or crossed_warn or significant_decay

    fec_match_annotations: tuple[tuple[str, AnnotationValue], ...] = (
        (("ber_transient_spike", True),) if is_transient_spike else ()
    )

    if fec_crit_reasons or mac_reasons:
        detector_name = "fec_ber_cliff_critical" if fec_crit_reasons else "mac_link_errors"
        crit_evidence = list(fec_crit_reasons + mac_reasons)
        if sample_spike_note is not None and ber is not None and ber >= policy.pre_fec_ber_critical:
            crit_evidence.append(sample_spike_note)
        matches.append(
            DetectorMatch(
                detector=detector_name,
                fault_group="fec_ber_cliff",
                action="ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS",
                severity="CRITICAL",
                confidence=0.93 if fec_crit_reasons else 0.89,
                evidence=tuple(crit_evidence),
                annotations=fec_match_annotations,
            )
        )
    elif (
        not fec.sync_lost_lanes
        and ber is not None
        and policy.pre_fec_ber_warn <= ber < policy.pre_fec_ber_critical
    ):
        warn_evidence = [
            f"raw pre-FEC BER {ber:.2e} in warn band "
            f"[{policy.pre_fec_ber_warn:.1e}, {policy.pre_fec_ber_critical:.1e})"
        ]
        if sample_spike_note is not None:
            warn_evidence.append(sample_spike_note)
        matches.append(
            DetectorMatch(
                detector="fec_ber_warn",
                fault_group="fec_ber_cliff",
                action="SCHEDULE_OPTICAL_CLEAN_AND_MONITOR",
                severity="WARN",
                confidence=0.82,
                evidence=tuple(warn_evidence),
                annotations=fec_match_annotations,
            )
        )

    # 9. Link-down state with otherwise nominal DOM and counters (never return PASS).
    if not matches and telemetry.link_state.upper() in _DOWN_STATES:
        matches.append(
            DetectorMatch(
                detector="link_down_nominal_dom",
                fault_group="link_down_nominal_dom",
                action="VERIFY_PORT_ADMIN_STATE_AND_REMOTE_LINK",
                severity="CRITICAL",
                confidence=0.80,
                evidence=(
                    f"link state {telemetry.link_state} with nominal DOM and error counters",
                ),
            )
        )

    return matches


def _merge_annotations(
    matches: list[DetectorMatch], telemetry: PortTelemetry | None = None
) -> tuple[tuple[str, AnnotationValue], ...]:
    merged: dict[str, AnnotationValue] = {}
    for match in matches:
        for k, v in match.annotations:
            if k in merged and isinstance(v, bool) and isinstance(merged[k], bool):
                merged[k] = merged[k] or v
            else:
                merged[k] = v
    if telemetry is not None:
        fec = telemetry.fec
        if fec.ber_sample_count > 1:
            merged["ber_sample_count"] = fec.ber_sample_count
            if fec.peak_sample_index is not None:
                merged["peak_sample_index"] = fec.peak_sample_index
            if fec.latest_pre_fec_ber is not None:
                merged["latest_pre_fec_ber"] = fec.latest_pre_fec_ber
        if telemetry.eeprom_read_error is not None:
            merged["eeprom_read_error"] = telemetry.eeprom_read_error
    return tuple(sorted(merged.items()))


def evaluate_telemetry(telemetry: PortTelemetry, bundle: ProfileBundle) -> PortVerdict:
    """Evaluate normalized telemetry across all detectors with fail-closed conflict handling."""
    profile = bundle.profiles[telemetry.profile_name]
    physics = compute_physics(telemetry, profile, bundle.env_defaults, bundle.fec_policy)
    matches = _run_detectors(telemetry, physics, bundle)
    annotations = _merge_annotations(matches, telemetry)

    if not matches:
        score, is_down, ucw_delta = _compute_priority_score(
            "PASS", telemetry, physics, bundle.fec_policy
        )
        return PortVerdict(
            link_id=telemetry.link_id,
            parser_format=telemetry.parser_format,
            profile_name=telemetry.profile_name,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            status="PASS",
            fault_group="none",
            action="NO_ACTION",
            confidence=1.0,
            priority_score=score,
            is_link_down=is_down,
            uncorrectable_delta=ucw_delta,
            exit_code=EXIT_PASS,
            matches=(),
            evidence=("all DOM, skew, environmental, and FEC checks within thresholds",),
            annotations=annotations,
            physics=physics,
            parse_warnings=telemetry.parse_warnings,
        )

    distinct_groups = {m.fault_group for m in matches}
    distinct_actions = {m.action for m in matches}
    combined_evidence: list[str] = []
    for match in matches:
        for item in match.evidence:
            if item not in combined_evidence:
                combined_evidence.append(item)

    if len(distinct_groups) == 1 and len(distinct_actions) == 1:
        fault_group = next(iter(distinct_groups))
        action = next(iter(distinct_actions))
        status = "CRITICAL" if any(m.severity == "CRITICAL" for m in matches) else "WARN"
        confidence = max(m.confidence for m in matches)
        score, is_down, ucw_delta = _compute_priority_score(
            status, telemetry, physics, bundle.fec_policy
        )
        return PortVerdict(
            link_id=telemetry.link_id,
            parser_format=telemetry.parser_format,
            profile_name=telemetry.profile_name,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            status=status,
            fault_group=fault_group,
            action=action,
            confidence=confidence,
            priority_score=score,
            is_link_down=is_down,
            uncorrectable_delta=ucw_delta,
            exit_code=EXIT_ACTION,
            matches=tuple(matches),
            evidence=tuple(combined_evidence),
            annotations=annotations,
            physics=physics,
            parse_warnings=telemetry.parse_warnings,
        )

    score, is_down, ucw_delta = _compute_priority_score(
        "ESCALATE_HUMAN", telemetry, physics, bundle.fec_policy
    )
    conflict_note = "conflicting fault groups detected: " + ", ".join(sorted(distinct_groups))
    return PortVerdict(
        link_id=telemetry.link_id,
        parser_format=telemetry.parser_format,
        profile_name=telemetry.profile_name,
        profile_sha256=bundle.sha256,
        schema_version=bundle.schema_version,
        status="ESCALATE_HUMAN",
        fault_group="multi_fault_conflict",
        action="ESCALATE_MULTI_FAULT_CONFLICT",
        confidence=0.0,
        priority_score=score,
        is_link_down=is_down,
        uncorrectable_delta=ucw_delta,
        exit_code=EXIT_ESCALATE,
        matches=tuple(matches),
        evidence=(conflict_note, *combined_evidence),
        annotations=annotations,
        physics=physics,
        parse_warnings=telemetry.parse_warnings,
    )


def incomplete_telemetry_verdict(
    link_id: str,
    bundle: ProfileBundle,
    reason_code: str,
    message: str,
) -> PortVerdict:
    """Construct Gate 1 fail-closed verdict when telemetry cannot be safely parsed."""
    score, is_down, ucw_delta = _compute_priority_score(
        "ESCALATE_HUMAN", None, None, bundle.fec_policy
    )
    return PortVerdict(
        link_id=link_id,
        parser_format=None,
        profile_name=None,
        profile_sha256=bundle.sha256,
        schema_version=bundle.schema_version,
        status="ESCALATE_HUMAN",
        fault_group="incomplete_telemetry",
        action="ESCALATE_INCOMPLETE_TELEMETRY",
        confidence=0.0,
        priority_score=score,
        is_link_down=is_down,
        uncorrectable_delta=ucw_delta,
        exit_code=EXIT_ESCALATE,
        matches=(),
        evidence=(f"{reason_code}: {message}",),
        annotations=(),
        physics=None,
        errors=(f"{reason_code}: {message}",),
        parse_warnings=(),
    )


def analyze_file(
    path: Path,
    bundle: ProfileBundle,
    *,
    parser_format: str = "auto",
    profile_name: str | None = None,
    baseline_path: Path | None = None,
) -> PortVerdict:
    """Parse and evaluate one telemetry file, converting parse errors into Gate 1 verdicts."""
    try:
        telemetry = parse_telemetry_file(
            path,
            bundle,
            parser_format=parser_format,
            profile_name=profile_name,
            baseline_path=baseline_path,
        )
    except TelemetryParseError as exc:
        return incomplete_telemetry_verdict(
            exc.link_id or path.stem, bundle, exc.reason_code, str(exc)
        )
    return evaluate_telemetry(telemetry, bundle)


def sort_queue_verdicts(verdicts: list[PortVerdict]) -> list[PortVerdict]:
    """Order rack verdicts deterministically by priority score and tie-breakers."""
    return sorted(
        verdicts,
        key=lambda v: (-v.priority_score, -int(v.is_link_down), -v.uncorrectable_delta, v.link_id),
    )


def evaluate_queue(
    directory: Path,
    bundle: ProfileBundle,
    *,
    parser_format: str = "auto",
) -> RackQueueReport:
    """Evaluate all supported capture files in a rack directory."""
    files = sorted(
        p
        for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in _SUPPORTED_CAPTURE_EXTS
    )
    if not files:
        exts = sorted(_SUPPORTED_CAPTURE_EXTS)
        raise FileNotFoundError(f"no capture files ({exts}) in {directory}")

    parsed_records: list[PortTelemetry] = []
    verdicts: list[PortVerdict] = []
    for path in files:
        try:
            parsed_records.append(
                parse_telemetry_file(path, bundle, parser_format=parser_format)
            )
        except TelemetryParseError as exc:
            verdicts.append(
                incomplete_telemetry_verdict(
                    exc.link_id or path.stem, bundle, exc.reason_code, str(exc)
                )
            )

    primary_dom_by_serial: dict[str, PortTelemetry] = {}
    for tel in parsed_records:
        if tel.pf_index == 0 and tel.module_serial and tel.has_dom:
            primary_dom_by_serial[tel.module_serial] = tel

    for tel in parsed_records:
        evaluated_tel = tel
        if (
            tel.pf_index is not None
            and tel.pf_index > 0
            and tel.module_serial
            and not tel.has_dom
        ):
            primary = primary_dom_by_serial.get(tel.module_serial)
            if primary is not None:
                evaluated_tel = replace(
                    tel,
                    temperature_c=primary.temperature_c,
                    voltage_v=primary.voltage_v,
                    lanes=primary.lanes,
                    overrides=primary.overrides,
                    has_dom=True,
                    parse_warnings=(*tel.parse_warnings, "shared_dom_inherited_from_primary_pf"),
                )
        verdicts.append(evaluate_telemetry(evaluated_tel, bundle))

    ordered_verdicts = sort_queue_verdicts(verdicts)
    healthy = sum(1 for v in ordered_verdicts if v.exit_code == EXIT_PASS)
    action = sum(1 for v in ordered_verdicts if v.exit_code == EXIT_ACTION)
    escalate = sum(1 for v in ordered_verdicts if v.exit_code == EXIT_ESCALATE)
    max_exit = max(v.exit_code for v in ordered_verdicts)
    return RackQueueReport(
        profile_sha256=bundle.sha256,
        schema_version=bundle.schema_version,
        total_ports=len(ordered_verdicts),
        healthy_count=healthy,
        action_count=action,
        escalate_count=escalate,
        max_exit_code=max_exit,
        verdicts=tuple(ordered_verdicts),
    )
