"""Immutable data models for optical transceiver profiles, telemetry, and verdicts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

AnnotationValue = str | bool | float | int


@dataclass(frozen=True, slots=True)
class ThresholdBand:
    """Ordered low/high warning and alarm threshold band."""

    low_alarm: float
    low_warn: float
    high_warn: float
    high_alarm: float


@dataclass(frozen=True, slots=True)
class EnvThresholds:
    """Module temperature (C) and supply voltage (V) threshold bands."""

    temp_c: ThresholdBand
    vcc_v: ThresholdBand


@dataclass(frozen=True, slots=True)
class FECPolicy:
    """Policy constants governing KP4 RS-FEC(544,514), skew, and drift detection."""

    pre_fec_ber_warn: float
    pre_fec_ber_critical: float
    pre_fec_ber_cliff: float
    flap_threshold: int
    lane_skew_db_threshold: float
    uniform_spread_max_db: float
    sibling_nominal_spread_db: float
    sibling_nominal_fraction: float
    bias_drift_ratio: float
    tx_drop_from_median_db: float
    los_dbm_threshold: float


@dataclass(frozen=True, slots=True)
class TransceiverProfile:
    """MSA transceiver profile limits (per lane)."""

    name: str
    lane_count: int
    bank_size: int
    wavelength_nm: int
    fiber_type: str
    laser_tech: str
    rx_dbm: ThresholdBand
    rx_damage_dbm: float
    tx_dbm: ThresholdBand
    bias_ma: ThresholdBand


@dataclass(frozen=True, slots=True)
class ProfileBundle:
    """Validated profile configuration bundled with its SHA-256 digest."""

    schema_version: int
    sha256: str
    source_path: str
    env_defaults: EnvThresholds
    fec_policy: FECPolicy
    profiles: Mapping[str, TransceiverProfile]


@dataclass(frozen=True, slots=True)
class ThresholdOverrides:
    """Optional module-embedded DOM thresholds that supersede profile defaults."""

    temp_c: ThresholdBand | None = None
    vcc_v: ThresholdBand | None = None
    rx_dbm: ThresholdBand | None = None
    tx_dbm: ThresholdBand | None = None
    bias_ma: ThresholdBand | None = None


@dataclass(frozen=True, slots=True)
class LaneDOM:
    """Single optical lane DOM reading."""

    lane: int
    tx_bias_ma: float
    tx_dbm: float
    rx_dbm: float
    is_los: bool = False
    tx_los: bool = False
    alarms: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FECMetrics:
    """Link-level error, FEC, and stability counters."""

    raw_pre_fec_ber: float | None = None
    effective_ber: float | None = None
    effective_physical_errors: int | None = None
    uncorrectable_cw: int | None = None
    delta_uncorrectable_cw: int | None = None
    fcs_errors: int | None = None
    align_errors: int | None = None
    symbol_errors: int | None = None
    rx_errors: int | None = None
    tx_errors: int | None = None
    flap_count: int | None = None
    fec_type: str | None = None
    per_lane_pre_fec_ber: tuple[float | None, ...] = ()
    sync_lost_lanes: tuple[int, ...] = ()
    ber_sample_count: int = 1
    peak_sample_index: int | None = None
    latest_pre_fec_ber: float | None = None
    sample_worst_bers: tuple[float | None, ...] = ()


@dataclass(frozen=True, slots=True)
class PortTelemetry:
    """Normalized telemetry record for one optical port."""

    link_id: str
    parser_format: str
    profile_name: str
    temperature_c: float | None
    voltage_v: float | None
    lanes: tuple[LaneDOM, ...]
    fec: FECMetrics
    link_state: str = "UP"
    speed: str | None = None
    port_name: str | None = None
    overrides: ThresholdOverrides | None = None
    flags: tuple[str, ...] = ()
    parse_warnings: tuple[str, ...] = ()
    media_type: str = "OPTICAL"
    module_serial: str | None = None
    pf_index: int | None = None
    has_dom: bool = True
    thermal_drift_c_delta: float | None = None
    max_bias_delta_ma: float | None = None
    eeprom_read_error: str | None = None


@dataclass(frozen=True, slots=True)
class LaneMargin:
    """Computed threshold margins and limit flags for a single lane."""

    lane: int
    bank_index: int
    rx_dbm: float
    rx_margin_to_lw_db: float
    rx_margin_to_la_db: float
    tx_dbm: float
    tx_margin_to_lw_db: float
    bias_ma: float
    is_los: bool
    rx_below_lw: bool
    rx_below_la: bool
    rx_above_hw: bool
    rx_above_ha: bool
    rx_overdrive_damage_risk: bool
    tx_below_lw: bool
    tx_below_la: bool
    bias_low: bool
    bias_high_warn: bool
    bias_high_alarm: bool


@dataclass(frozen=True, slots=True)
class BankMetrics:
    """Independent optical bank summary (for example, 4-lane CWDM banks in 800G-2xFR4)."""

    bank_index: int
    lanes: tuple[int, ...]
    rx_skew_db: float | None
    rx_spread_db: float | None
    min_rx_dbm: float
    max_rx_dbm: float
    median_rx_dbm: float | None
    median_tx_dbm: float
    median_bias_ma: float
    los_lanes: tuple[int, ...]
    below_lw_lanes: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PhysicsSummary:
    """Derived physical-layer metrics attached to evaluated verdicts."""

    lane_margins: tuple[LaneMargin, ...]
    banks: tuple[BankMetrics, ...]
    overdrive_lanes: tuple[int, ...]
    rs544_cw_fail_prob: float | None
    fec_headroom_decades: float | None
    fec_cliff_ratio: float | None
    cliff_ber: float
    env_source: str
    optical_source: str


@dataclass(frozen=True, slots=True)
class DetectorMatch:
    """Single detector finding produced during non-short-circuit evaluation."""

    detector: str
    fault_group: str
    action: str
    severity: str
    confidence: float
    evidence: tuple[str, ...]
    annotations: tuple[tuple[str, AnnotationValue], ...] = ()


@dataclass(frozen=True, slots=True)
class PortVerdict:
    """Final deterministic triage verdict for a single port."""

    link_id: str
    parser_format: str | None
    profile_name: str | None
    profile_sha256: str
    schema_version: int
    status: str
    fault_group: str
    action: str
    confidence: float
    priority_score: float
    is_link_down: bool
    uncorrectable_delta: int
    exit_code: int
    matches: tuple[DetectorMatch, ...]
    evidence: tuple[str, ...]
    annotations: tuple[tuple[str, AnnotationValue], ...] = ()
    physics: PhysicsSummary | None = None
    errors: tuple[str, ...] = ()
    parse_warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RackQueueReport:
    """Priority-ordered triage report across a rack directory."""

    profile_sha256: str
    schema_version: int
    total_ports: int
    healthy_count: int
    action_count: int
    escalate_count: int
    max_exit_code: int
    verdicts: tuple[PortVerdict, ...]
