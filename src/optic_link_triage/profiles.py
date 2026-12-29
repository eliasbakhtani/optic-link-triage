"""Loader and strict validator for declarative transceiver threshold profiles."""

from __future__ import annotations

import hashlib
import importlib.resources
import math
import tomllib
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .models import (
    EnvThresholds,
    FECPolicy,
    ProfileBundle,
    ThresholdBand,
    TransceiverProfile,
)

SUPPORTED_SCHEMA_VERSION = 1

_TOP_LEVEL_KEYS = frozenset({"schema_version", "env_defaults", "fec_policy", "profiles"})
_ENV_KEYS = frozenset(
    {
        "temp_low_alarm_c",
        "temp_low_warn_c",
        "temp_high_warn_c",
        "temp_high_alarm_c",
        "vcc_low_alarm_v",
        "vcc_low_warn_v",
        "vcc_high_warn_v",
        "vcc_high_alarm_v",
    }
)
_FEC_KEYS = frozenset(
    {
        "pre_fec_ber_warn",
        "pre_fec_ber_critical",
        "pre_fec_ber_cliff",
        "flap_threshold",
        "lane_skew_db_threshold",
        "uniform_spread_max_db",
        "sibling_nominal_spread_db",
        "sibling_nominal_fraction",
        "bias_drift_ratio",
        "tx_drop_from_median_db",
        "los_dbm_threshold",
    }
)
_PROFILE_KEYS = frozenset(
    {
        "lane_count",
        "bank_size",
        "wavelength_nm",
        "fiber_type",
        "laser_tech",
        "rx_low_alarm_dbm",
        "rx_low_warn_dbm",
        "rx_high_warn_dbm",
        "rx_high_alarm_dbm",
        "rx_damage_dbm",
        "tx_low_alarm_dbm",
        "tx_low_warn_dbm",
        "tx_high_warn_dbm",
        "tx_high_alarm_dbm",
        "bias_low_alarm_ma",
        "bias_low_warn_ma",
        "bias_high_warn_ma",
        "bias_high_alarm_ma",
    }
)
_ALLOWED_FIBER_TYPES = frozenset({"SMF", "MMF"})
_ALLOWED_LASER_TECH = frozenset({"eml", "vcsel", "silicon_photonics", "dml"})
_ALLOWED_LANE_COUNTS = frozenset({1, 2, 4, 8, 16})


class ProfileValidationError(ValueError):
    """Raised when profiles.toml fails schema, type, or physical-bound checks."""


def default_profiles_path() -> Path:
    """Resolve profiles.toml from repo root, falling back to package resources."""
    repo_candidate = Path(__file__).resolve().parents[2] / "profiles.toml"
    if repo_candidate.is_file():
        return repo_candidate
    try:
        pkg_ref = importlib.resources.files("optic_link_triage").joinpath("profiles.toml")
        pkg_path = Path(str(pkg_ref))
        if pkg_path.is_file():
            return pkg_path
    except (ModuleNotFoundError, TypeError, OSError):
        pass
    raise ProfileValidationError(
        "default profiles.toml not found; pass --profiles <path>"
    )


def _check_keys(table: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    keys = set(table.keys())
    unknown = sorted(keys - allowed)
    missing = sorted(allowed - keys)
    if unknown:
        raise ProfileValidationError(f"{context}: unknown key(s): {', '.join(unknown)}")
    if missing:
        raise ProfileValidationError(f"{context}: missing key(s): {', '.join(missing)}")


def _require_table(val: Any, context: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ProfileValidationError(f"{context}: expected table, got {type(val).__name__}")
    return val


def _require_int(val: Any, context: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ProfileValidationError(
            f"{context}: expected int (not bool), got {type(val).__name__}"
        )
    return val


def _require_float(val: Any, context: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ProfileValidationError(
            f"{context}: expected finite number (not bool), got {type(val).__name__}"
        )
    fval = float(val)
    if not math.isfinite(fval):
        raise ProfileValidationError(f"{context}: value must be finite, got {val!r}")
    return fval


def _require_str(val: Any, context: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ProfileValidationError(f"{context}: expected non-empty string")
    return val.strip()


def _validate_band(band: ThresholdBand, context: str) -> ThresholdBand:
    if not (band.low_alarm < band.low_warn < band.high_warn < band.high_alarm):
        raise ProfileValidationError(
            f"{context}: expected low_alarm < low_warn < high_warn < high_alarm, got {band}"
        )
    return band


def _parse_env_defaults(raw: dict[str, Any]) -> EnvThresholds:
    _check_keys(raw, _ENV_KEYS, "env_defaults")
    temp = _validate_band(
        ThresholdBand(
            low_alarm=_require_float(raw["temp_low_alarm_c"], "env_defaults.temp_low_alarm_c"),
            low_warn=_require_float(raw["temp_low_warn_c"], "env_defaults.temp_low_warn_c"),
            high_warn=_require_float(raw["temp_high_warn_c"], "env_defaults.temp_high_warn_c"),
            high_alarm=_require_float(raw["temp_high_alarm_c"], "env_defaults.temp_high_alarm_c"),
        ),
        "env_defaults.temp_c",
    )
    vcc = _validate_band(
        ThresholdBand(
            low_alarm=_require_float(raw["vcc_low_alarm_v"], "env_defaults.vcc_low_alarm_v"),
            low_warn=_require_float(raw["vcc_low_warn_v"], "env_defaults.vcc_low_warn_v"),
            high_warn=_require_float(raw["vcc_high_warn_v"], "env_defaults.vcc_high_warn_v"),
            high_alarm=_require_float(raw["vcc_high_alarm_v"], "env_defaults.vcc_high_alarm_v"),
        ),
        "env_defaults.vcc_v",
    )
    if vcc.low_alarm <= 0.0:
        raise ProfileValidationError("env_defaults.vcc_low_alarm_v must be > 0")
    return EnvThresholds(temp_c=temp, vcc_v=vcc)


def _parse_fec_policy(raw: dict[str, Any]) -> FECPolicy:
    _check_keys(raw, _FEC_KEYS, "fec_policy")
    warn = _require_float(raw["pre_fec_ber_warn"], "fec_policy.pre_fec_ber_warn")
    crit = _require_float(raw["pre_fec_ber_critical"], "fec_policy.pre_fec_ber_critical")
    cliff = _require_float(raw["pre_fec_ber_cliff"], "fec_policy.pre_fec_ber_cliff")
    if not (0.0 < warn < crit < cliff < 1.0):
        raise ProfileValidationError(
            "fec_policy: expected 0 < pre_fec_ber_warn < pre_fec_ber_critical "
            "< pre_fec_ber_cliff < 1"
        )

    flap_threshold = _require_int(raw["flap_threshold"], "fec_policy.flap_threshold")
    if flap_threshold < 1:
        raise ProfileValidationError("fec_policy.flap_threshold must be >= 1")

    lane_skew = _require_float(raw["lane_skew_db_threshold"], "fec_policy.lane_skew_db_threshold")
    uniform_spread = _require_float(
        raw["uniform_spread_max_db"], "fec_policy.uniform_spread_max_db"
    )
    sibling_spread = _require_float(
        raw["sibling_nominal_spread_db"], "fec_policy.sibling_nominal_spread_db"
    )
    sibling_frac = _require_float(
        raw["sibling_nominal_fraction"], "fec_policy.sibling_nominal_fraction"
    )
    bias_ratio = _require_float(raw["bias_drift_ratio"], "fec_policy.bias_drift_ratio")
    tx_drop = _require_float(raw["tx_drop_from_median_db"], "fec_policy.tx_drop_from_median_db")
    los_thresh = _require_float(raw["los_dbm_threshold"], "fec_policy.los_dbm_threshold")

    if lane_skew <= 0.0:
        raise ProfileValidationError("fec_policy.lane_skew_db_threshold must be > 0")
    if uniform_spread <= 0.0:
        raise ProfileValidationError("fec_policy.uniform_spread_max_db must be > 0")
    if sibling_spread <= 0.0:
        raise ProfileValidationError("fec_policy.sibling_nominal_spread_db must be > 0")
    if not (0.0 < sibling_frac <= 1.0):
        raise ProfileValidationError("fec_policy.sibling_nominal_fraction must be in (0, 1]")
    if bias_ratio <= 1.0:
        raise ProfileValidationError("fec_policy.bias_drift_ratio must be > 1.0")
    if tx_drop <= 0.0:
        raise ProfileValidationError("fec_policy.tx_drop_from_median_db must be > 0")
    if los_thresh >= 0.0:
        raise ProfileValidationError("fec_policy.los_dbm_threshold must be < 0 dBm")

    return FECPolicy(
        pre_fec_ber_warn=warn,
        pre_fec_ber_critical=crit,
        pre_fec_ber_cliff=cliff,
        flap_threshold=flap_threshold,
        lane_skew_db_threshold=lane_skew,
        uniform_spread_max_db=uniform_spread,
        sibling_nominal_spread_db=sibling_spread,
        sibling_nominal_fraction=sibling_frac,
        bias_drift_ratio=bias_ratio,
        tx_drop_from_median_db=tx_drop,
        los_dbm_threshold=los_thresh,
    )


def _parse_profile(name: str, raw: dict[str, Any]) -> TransceiverProfile:
    ctx = f"profiles.{name}"
    _check_keys(raw, _PROFILE_KEYS, ctx)
    lane_count = _require_int(raw["lane_count"], f"{ctx}.lane_count")
    if lane_count not in _ALLOWED_LANE_COUNTS:
        raise ProfileValidationError(
            f"{ctx}.lane_count must be one of {sorted(_ALLOWED_LANE_COUNTS)}, got {lane_count}"
        )
    bank_size = _require_int(raw["bank_size"], f"{ctx}.bank_size")
    if bank_size < 1 or bank_size > lane_count or lane_count % bank_size != 0:
        raise ProfileValidationError(
            f"{ctx}.bank_size ({bank_size}) must divide lane_count ({lane_count})"
        )
    wavelength_nm = _require_int(raw["wavelength_nm"], f"{ctx}.wavelength_nm")
    if wavelength_nm <= 0:
        raise ProfileValidationError(f"{ctx}.wavelength_nm must be > 0")

    fiber_type = _require_str(raw["fiber_type"], f"{ctx}.fiber_type")
    if fiber_type not in _ALLOWED_FIBER_TYPES:
        raise ProfileValidationError(
            f"{ctx}.fiber_type must be one of {sorted(_ALLOWED_FIBER_TYPES)}, got {fiber_type!r}"
        )
    laser_tech = _require_str(raw["laser_tech"], f"{ctx}.laser_tech")
    if laser_tech not in _ALLOWED_LASER_TECH:
        raise ProfileValidationError(
            f"{ctx}.laser_tech must be one of {sorted(_ALLOWED_LASER_TECH)}, got {laser_tech!r}"
        )

    rx_band = _validate_band(
        ThresholdBand(
            low_alarm=_require_float(raw["rx_low_alarm_dbm"], f"{ctx}.rx_low_alarm_dbm"),
            low_warn=_require_float(raw["rx_low_warn_dbm"], f"{ctx}.rx_low_warn_dbm"),
            high_warn=_require_float(raw["rx_high_warn_dbm"], f"{ctx}.rx_high_warn_dbm"),
            high_alarm=_require_float(raw["rx_high_alarm_dbm"], f"{ctx}.rx_high_alarm_dbm"),
        ),
        f"{ctx}.rx_dbm",
    )
    rx_damage = _require_float(raw["rx_damage_dbm"], f"{ctx}.rx_damage_dbm")
    if rx_damage < rx_band.high_alarm:
        raise ProfileValidationError(
            f"{ctx}.rx_damage_dbm ({rx_damage}) must be >= rx_high_alarm_dbm ({rx_band.high_alarm})"
        )
    tx_band = _validate_band(
        ThresholdBand(
            low_alarm=_require_float(raw["tx_low_alarm_dbm"], f"{ctx}.tx_low_alarm_dbm"),
            low_warn=_require_float(raw["tx_low_warn_dbm"], f"{ctx}.tx_low_warn_dbm"),
            high_warn=_require_float(raw["tx_high_warn_dbm"], f"{ctx}.tx_high_warn_dbm"),
            high_alarm=_require_float(raw["tx_high_alarm_dbm"], f"{ctx}.tx_high_alarm_dbm"),
        ),
        f"{ctx}.tx_dbm",
    )
    bias_band = _validate_band(
        ThresholdBand(
            low_alarm=_require_float(raw["bias_low_alarm_ma"], f"{ctx}.bias_low_alarm_ma"),
            low_warn=_require_float(raw["bias_low_warn_ma"], f"{ctx}.bias_low_warn_ma"),
            high_warn=_require_float(raw["bias_high_warn_ma"], f"{ctx}.bias_high_warn_ma"),
            high_alarm=_require_float(raw["bias_high_alarm_ma"], f"{ctx}.bias_high_alarm_ma"),
        ),
        f"{ctx}.bias_ma",
    )
    if bias_band.low_alarm < 0.0:
        raise ProfileValidationError(f"{ctx}.bias_low_alarm_ma must be >= 0")

    return TransceiverProfile(
        name=name,
        lane_count=lane_count,
        bank_size=bank_size,
        wavelength_nm=wavelength_nm,
        fiber_type=fiber_type,
        laser_tech=laser_tech,
        rx_dbm=rx_band,
        rx_damage_dbm=rx_damage,
        tx_dbm=tx_band,
        bias_ma=bias_band,
    )


def load_profiles(path: Path | None = None) -> ProfileBundle:
    """Load, validate, and SHA-256 fingerprint a profiles.toml file."""
    target = Path(path) if path is not None else default_profiles_path()
    if not target.is_file():
        raise ProfileValidationError(f"profiles file not found: {target}")

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise ProfileValidationError(f"unable to read profiles file {target}: {exc}") from exc

    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileValidationError(f"invalid TOML in {target}: {exc}") from exc

    _check_keys(doc, _TOP_LEVEL_KEYS, "root")
    schema_version = _require_int(doc["schema_version"], "schema_version")
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise ProfileValidationError(
            f"unsupported schema_version {schema_version} (expected {SUPPORTED_SCHEMA_VERSION})"
        )

    env_defaults = _parse_env_defaults(_require_table(doc["env_defaults"], "env_defaults"))
    fec_policy = _parse_fec_policy(_require_table(doc["fec_policy"], "fec_policy"))
    raw_profiles = _require_table(doc["profiles"], "profiles")
    if not raw_profiles:
        raise ProfileValidationError("profiles table must contain at least one profile")

    parsed: dict[str, TransceiverProfile] = {}
    for name in sorted(raw_profiles.keys()):
        if not name.strip():
            raise ProfileValidationError("profile name must be non-empty")
        parsed[name] = _parse_profile(name, _require_table(raw_profiles[name], f"profiles.{name}"))

    return ProfileBundle(
        schema_version=schema_version,
        sha256=digest,
        source_path=str(target),
        env_defaults=env_defaults,
        fec_policy=fec_policy,
        profiles=MappingProxyType(parsed),
    )
