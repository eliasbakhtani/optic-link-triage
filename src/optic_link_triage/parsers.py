"""Parsers for Linux ethtool -m, Arista EOS DOM/error counters, mlxlink, and switch_ber."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from .models import (
    FECMetrics,
    LaneDOM,
    PortTelemetry,
    ProfileBundle,
    ThresholdBand,
    ThresholdOverrides,
)

MAX_INPUT_BYTES = 10 * 1024 * 1024
LOS_DBM = -40.0
DEFAULT_LOS_CUTOFF_DBM = -39.9
POWER_UNIT_TOLERANCE_DB = 0.25

_PROFILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b800G(?:BASE)?-?2xFR4\b", re.I), "800G-2xFR4"),
    (re.compile(r"\b2x400G(?:BASE)?-?FR4\b", re.I), "800G-2xFR4"),
    (re.compile(r"\b800G(?:BASE)?-?DR8\b", re.I), "800G-DR8"),
    (re.compile(r"\b400G(?:BASE)?-?DR4\b", re.I), "400G-DR4"),
    (re.compile(r"\b800G(?:BASE)?-?SR8\b", re.I), "800G-SR8"),
    (re.compile(r"\b400G(?:BASE)?-?SR4\b", re.I), "400G-SR4"),
)

_META_LINE_RE = re.compile(r"^\s*#\s*([A-Za-z0-9_.-]+)\s*:\s*(.+?)\s*$")
_NON_FINITE_RE = re.compile(r"^(?:[+-]?nan|[+-]?inf(?:inity)?)$", re.I)
_LOS_TOKEN_RE = re.compile(r"^(?:los|-inf(?:inity)?|n/?a\s*\(los\))$", re.I)
_SCI_ZERO_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+$")
_ZERO_MANTISSA_RE = re.compile(r"^[+]?0*(?:\.0*)?(?:[eE][+-]?[0-9]+)?$")
_INT_COMMAS_RE = re.compile(r"^[0-9][0-9,]*$")

_ETH_TEMP_RE = re.compile(
    r"^\s*Module temperature\s*:\s*([^\s/]+)\s*(?:degrees\s*C|C)\b",
    re.I,
)
_ETH_VCC_RE = re.compile(r"^\s*Module voltage\s*:\s*([^\s/]+)\s*V\b", re.I)
_ETH_LANE_BIAS_RE = re.compile(
    r"^\s*(?:Laser|TX)\s+bias\s+current\s*\((?:Channel|Lane)\s*(\d+)\)\s*:\s*([^\s]+)\s*mA\b",
    re.I,
)
_ETH_LANE_TX_RE = re.compile(
    r"^\s*Laser\s+output\s+power\s*\((?:Channel|Lane)\s*(\d+)\)\s*:\s*(.+?)\s*$",
    re.I,
)
_ETH_LANE_RX_RE = re.compile(
    r"^\s*(?:Receiver\s+signal\s+average\s+optical\s+power|Laser\s+rx\s+power)"
    r"\s*\((?:Channel|Lane)\s*(\d+)\)\s*:\s*(.+?)\s*$",
    re.I,
)
_ETH_THRESH_RE = re.compile(
    r"^\s*(Module temperature|Module voltage|Laser bias current|"
    r"Laser output power|Receiver power|Laser rx power)\s+"
    r"(high|low)\s+(alarm|warning)\s+threshold\s*:\s*(.+?)\s*$",
    re.I,
)
_ETH_FLAG_RE = re.compile(
    r"^\s*(.+?(?:alarm|warning)(?:\s*\((?:Channel|Lane)\s*\d+\))?)\s*:\s*(On|Off)\s*$",
    re.I,
)
_ETH_STATE_RE = re.compile(r"^\s*(?:Link\s+state|Oper\s+state)\s*:\s*(\S+)\s*$", re.I)

_EOS_TEMP_KV_RE = re.compile(r"^\s*Temperature(?:\s*\(C\))?\s*:\s*([^\s]+)", re.I)
_EOS_VCC_KV_RE = re.compile(r"^\s*Voltage(?:\s*\(V\))?\s*:\s*([^\s]+)", re.I)
_EOS_PORT_HEADER_RE = re.compile(r"^\s*((?:Ethernet|Et)\d+(?:/\d+)*)\s*$", re.I)
_EOS_PORT_ENV_ROW_RE = re.compile(
    r"^\s*((?:Ethernet|Et)\d+(?:/\d+)*)\s+([^\s]+)\s+([^\s]+)\s*$",
    re.I,
)
_EOS_LANE_ROW_RE = re.compile(
    r"^\s*(\d+)\s+([^\s]+)\s+([^\s]+)\s+([^\s]+)(?:\s+(\S+))?\s*$"
)
_EOS_ERR_KV_RE = re.compile(
    r"^\s*(FCS|Align|Symbol|Rx|Tx|Uncorrectable(?:\s+CW|\s+Codewords)?|"
    r"Link\s*Flap(?:s|\s+Count)?|Flaps?)(?:\s+errors?)?\s*:\s*([^\s]+)\s*$",
    re.I,
)
_EOS_ERR_TABLE_HDR_RE = re.compile(r"\bPort\b.*\b(?:FCS|Align|Symbol|Rx|Tx)\b", re.I)

_MLX_KV_RE = re.compile(r"^\s*([^:#]+?)\s*:\s*(.+?)\s*$")
_MLX_LANE_KEY_RE = re.compile(
    r"^(TX Bias Current|TX Power|RX Power)\s*(?:\(\s*Lane\s*(\d+)\s*\)|\[.*?\])?$",
    re.I,
)
_MLX_UNIT_IN_KEY_RE = re.compile(r"\[([^\]]+)\]")

_SYNC_LOST_STATES = frozenset({"LINK_DOWN", "NO_SYNC", "UNLOCKED", "LOSS_OF_SYNC"})
_INVALID_SERIAL_TOKENS = frozenset({"", "NA", "NONE", "NOTPRESENT", "UNKNOWN"})
_DAC_MEDIA_RE = re.compile(r"\b(?:CR[1248]|DAC|PASSIVE\s+COPPER|COPPER)\b", re.I)
_AOC_MEDIA_RE = re.compile(r"\b(?:AOC|ACTIVE\s+OPTICAL)\b", re.I)
_SW_FPP_HDR_RE = re.compile(
    r"^\s*(fpp\d+)\(\s*\d+\s*\)\s+(\S+)\s+(\d+)\s+(\S+)(.*)$",
    re.I,
)
_SW_FPP_BER_RE = re.compile(r"^\s*(fpp\d+)\[(\d+)\]\s*:\s*([^\s]+)\s*$", re.I)
_SW_PRBS_ROW_RE = re.compile(r"^\s*\|\s*(.+?)\s*\|\s*$")
_SW_SFP_PASS_RE = re.compile(r"^\s*SFP\s+test\s+all\b", re.I)
_SW_SAMPLE_HDR_RE = re.compile(
    r"^\s*(?:[=\-*#]+\s*)?(?:"
    r"\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]?"
    r"|Sample\s*#?\s*\d+"
    r")\b",
    re.I,
)
_SW_SEP_LINE_RE = re.compile(r"^\s*[=\-]{5,}[=\-+\s]*$")
_SW_EEPROM_ERR_RE = re.compile(
    r"(?:Failed\s+to\s+read\b.*?\bret\s*=\s*(-?\d+)"
    r"|eeprom\s+read\s+failed\b.*?\bret\s*=\s*(-?\d+)"
    r"|i2c\s+read\s+failed\b.*?\bret\s*=\s*(-?\d+))",
    re.I,
)
_SW_SERIAL_RE = re.compile(
    r"\b(?:(?:Module|Vendor)\s+)?Serial(?:\s+(?:Number|Num))?\s*:\s*(.+?)"
    r"(?=\s{2,}|\s+(?:Vendor|Part\s+(?:Number|Num)|Medium\s+Type|Media\s+Type|Cable\s+Type|"
    r"Temp(?:erature)?|Port)\s*:|$)",
    re.I,
)
_SW_MEDIA_RE = re.compile(
    r"\b(?:Medium|Media|Cable)\s+Type\s*:\s*(.+?)"
    r"(?=\s{2,}|\s+(?:Vendor|Part\s+(?:Number|Num)|Serial(?:\s+(?:Number|Num))?|"
    r"Temp(?:erature)?|Port)\s*:|$)",
    re.I,
)
_SW_PART_RE = re.compile(
    r"\b(?:Vendor\s+)?Part\s+(?:Number|Num)\s*:\s*(.+?)"
    r"(?=\s{2,}|\s+(?:Vendor|Serial(?:\s+(?:Number|Num))?|Medium\s+Type|Media\s+Type|"
    r"Cable\s+Type|Temp(?:erature)?|Port)\s*:|$)",
    re.I,
)
_SW_TEMP_RE = re.compile(r"\bTemp(?:erature)?(?:\s*\[C\]|\s*\(C\))?\s*:\s*([^\s,;]+)", re.I)
_SW_PORT_PREFIX_RE = re.compile(r"^\s*(Port\s+\d+)\s*:", re.I)
_SW_FEC_TOKEN_RE = re.compile(r"\b(RS544[^\s]*|RS-FEC[^\s]*|KP4[^\s]*)\b", re.I)
_CR_LANE_HINT_RE = re.compile(r"\b(?:400G|800G|200G|100G)?-?CR(\d+)\b", re.I)


class TelemetryParseError(ValueError):
    """Raised when telemetry fails size, syntax, completeness, or sanity checks."""

    def __init__(self, reason_code: str, message: str, link_id: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.link_id = link_id


def _read_bounded_utf8(path: Path, link_id: str, *, error_prefix: str = "") -> str:
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        code = f"{error_prefix}io_error" if error_prefix else "io_error"
        raise TelemetryParseError(code, f"cannot read {path}: {exc}", link_id) from exc
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise TelemetryParseError(
            "input_too_large",
            f"file {path.name} exceeds {MAX_INPUT_BYTES} byte limit",
            link_id,
        )
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        code = f"{error_prefix}invalid_encoding" if error_prefix else "invalid_encoding"
        raise TelemetryParseError(
            code, f"file {path.name} is not valid UTF-8: {exc}", link_id
        ) from exc


def _parse_finite_float(token: str, field_name: str, link_id: str) -> float:
    cleaned = token.strip()
    if not cleaned:
        raise TelemetryParseError("missing_value", f"{field_name}: empty value", link_id)
    if _NON_FINITE_RE.match(cleaned):
        raise TelemetryParseError(
            "non_finite_value", f"{field_name}: non-finite value {cleaned!r}", link_id
        )
    try:
        val = float(cleaned)
    except ValueError as exc:
        raise TelemetryParseError(
            "invalid_number", f"{field_name}: invalid float {cleaned!r}", link_id
        ) from exc
    if not math.isfinite(val):
        raise TelemetryParseError(
            "non_finite_value", f"{field_name}: non-finite value {cleaned!r}", link_id
        )
    return val


def _parse_nonneg_bias(token: str, field_name: str, link_id: str) -> float:
    val = _parse_finite_float(token, field_name, link_id)
    if val < 0.0:
        raise TelemetryParseError(
            "invalid_bias", f"{field_name}: negative bias current {val} mA", link_id
        )
    return val


def _parse_nonneg_int(token: str, field_name: str, link_id: str) -> int:
    cleaned = token.strip()
    if not _INT_COMMAS_RE.match(cleaned):
        raise TelemetryParseError(
            "invalid_integer",
            f"{field_name}: expected non-negative integer, got {cleaned!r}",
            link_id,
        )
    return int(cleaned.replace(",", ""))


def _parse_ber(
    token: str,
    field_name: str,
    link_id: str,
    *,
    allow_sentinel_zero: bool = False,
) -> float:
    cleaned = token.strip()
    if _NON_FINITE_RE.match(cleaned):
        raise TelemetryParseError(
            "non_finite_value", f"{field_name}: non-finite BER {cleaned!r}", link_id
        )
    try:
        val = float(cleaned)
    except ValueError as exc:
        raise TelemetryParseError(
            "invalid_number", f"{field_name}: invalid BER {cleaned!r}", link_id
        ) from exc
    if not math.isfinite(val):
        raise TelemetryParseError(
            "non_finite_value", f"{field_name}: non-finite BER {cleaned!r}", link_id
        )
    if val < 0.0 or val > 1.0:
        raise TelemetryParseError(
            "out_of_range", f"{field_name}: BER out of [0, 1] range: {val!r}", link_id
        )
    if val == 0.0 and not _ZERO_MANTISSA_RE.match(cleaned):
        if allow_sentinel_zero and _SCI_ZERO_RE.match(cleaned):
            return 0.0
        raise TelemetryParseError(
            "ber_underflow",
            f"{field_name}: non-zero BER underflowed to 0.0: {cleaned!r}",
            link_id,
        )
    if allow_sentinel_zero and 0.0 < val <= 1e-200 and _SCI_ZERO_RE.match(cleaned):
        return 0.0
    return val


def _normalize_dbm(dbm: float, los_cutoff_dbm: float) -> tuple[float, bool]:
    if dbm <= los_cutoff_dbm:
        return (LOS_DBM, True)
    return (dbm, False)


def _mw_to_power(
    mw: float, field_name: str, link_id: str, los_cutoff_dbm: float
) -> tuple[float, bool]:
    if mw < 0.0:
        raise TelemetryParseError(
            "invalid_optical_power", f"{field_name}: negative mW value {mw}", link_id
        )
    if mw == 0.0:
        return (LOS_DBM, True)
    return _normalize_dbm(10.0 * math.log10(mw), los_cutoff_dbm)


def parse_optical_power(
    raw: str,
    field_name: str,
    link_id: str,
    *,
    default_unit: str = "dBm",
    los_cutoff_dbm: float = DEFAULT_LOS_CUTOFF_DBM,
) -> tuple[float, bool]:
    """Parse an optical power expression into (dbm, is_los), handling mW, dBm, -inf, and LOS."""
    text = raw.strip()
    if not text:
        raise TelemetryParseError("missing_value", f"{field_name}: empty optical power", link_id)

    if _LOS_TOKEN_RE.match(text):
        return (LOS_DBM, True)

    if "/" in text:
        parts = [p.strip() for p in text.split("/") if p.strip()]
        if not parts:
            raise TelemetryParseError(
                "invalid_optical_power", f"{field_name}: unparseable power {text!r}", link_id
            )
        mw_val: float | None = None
        dbm_val: float | None = None
        saw_los = False
        for part in parts:
            m_mw = re.match(r"^([^\s]+)\s*mW$", part, re.I)
            m_dbm = re.match(r"^([^\s]+)\s*dBm$", part, re.I)
            if m_mw:
                tok = m_mw.group(1)
                val = _parse_finite_float(tok, field_name, link_id)
                if val < 0.0:
                    raise TelemetryParseError(
                        "invalid_optical_power", f"{field_name}: negative mW value {val}", link_id
                    )
                mw_val = val
                if val == 0.0:
                    saw_los = True
            elif m_dbm:
                tok = m_dbm.group(1)
                if _LOS_TOKEN_RE.match(tok):
                    saw_los = True
                else:
                    dbm_val = _parse_finite_float(tok, field_name, link_id)
            elif _LOS_TOKEN_RE.match(part):
                saw_los = True
            elif _NON_FINITE_RE.match(part):
                raise TelemetryParseError(
                    "non_finite_value", f"{field_name}: non-finite value {part!r}", link_id
                )
            else:
                raise TelemetryParseError(
                    "invalid_optical_power",
                    f"{field_name}: unrecognized power token {part!r}",
                    link_id,
                )
        if saw_los:
            if dbm_val is not None and dbm_val > los_cutoff_dbm:
                raise TelemetryParseError(
                    "power_unit_mismatch",
                    f"{field_name}: LOS mW disagrees with active {dbm_val:.2f} dBm",
                    link_id,
                )
            if mw_val is not None and mw_val > 0.0:
                calc_dbm = 10.0 * math.log10(mw_val)
                if calc_dbm > los_cutoff_dbm:
                    raise TelemetryParseError(
                        "power_unit_mismatch",
                        f"{field_name}: active {mw_val} mW disagrees with LOS dBm",
                        link_id,
                    )
            return (LOS_DBM, True)
        if mw_val is not None and dbm_val is not None:
            calc_dbm = 10.0 * math.log10(mw_val)
            if abs(calc_dbm - dbm_val) > POWER_UNIT_TOLERANCE_DB:
                raise TelemetryParseError(
                    "power_unit_mismatch",
                    f"{field_name}: {mw_val} mW ({calc_dbm:.2f} dBm) disagrees "
                    f"with {dbm_val:.2f} dBm",
                    link_id,
                )
            return _normalize_dbm(dbm_val, los_cutoff_dbm)
        if dbm_val is not None:
            return _normalize_dbm(dbm_val, los_cutoff_dbm)
        if mw_val is not None:
            return _mw_to_power(mw_val, field_name, link_id, los_cutoff_dbm)
        raise TelemetryParseError(
            "invalid_optical_power", f"{field_name}: unparseable power {text!r}", link_id
        )

    m_mw = re.match(r"^([^\s]+)\s*mW$", text, re.I)
    if m_mw:
        val = _parse_finite_float(m_mw.group(1), field_name, link_id)
        return _mw_to_power(val, field_name, link_id, los_cutoff_dbm)

    m_dbm = re.match(r"^([^\s]+)\s*dBm$", text, re.I)
    if m_dbm:
        tok = m_dbm.group(1)
        if _LOS_TOKEN_RE.match(tok):
            return (LOS_DBM, True)
        val = _parse_finite_float(tok, field_name, link_id)
        return _normalize_dbm(val, los_cutoff_dbm)

    if default_unit.lower() == "mw":
        val = _parse_finite_float(text, field_name, link_id)
        return _mw_to_power(val, field_name, link_id, los_cutoff_dbm)

    val = _parse_finite_float(text, field_name, link_id)
    return _normalize_dbm(val, los_cutoff_dbm)


def _normalize_console_capture(text: str) -> str:
    """Normalize line endings and repair common glued console table/prompt boundaries."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\|\|\s*(?=\d)", "|\n|", normalized)
    normalized = re.sub(
        r"(?<=[^\s\n])\s*(?=\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})",
        "\n",
        normalized,
    )
    normalized = re.sub(r"(?<=[^\s\n])\s*(?=fpp\d+\[\d+\])", "\n", normalized, flags=re.I)
    normalized = re.sub(r"(?<=[^\s\n])\s*(?=Port\s+\d+\s*:)", "\n", normalized, flags=re.I)
    normalized = re.sub(r"(?<=[^\s\n-+])\s*(?=-{5,})", "\n", normalized)
    normalized = re.sub(r"(-{5,}[+-]*)\s*(?=[^\s\n-+])", r"\1\n", normalized)
    return normalized


def _clean_module_serial(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    compact = re.sub(r"[\s/_-]+", "", stripped).upper()
    if compact in _INVALID_SERIAL_TOKENS:
        return None
    return stripped


def _extract_metadata(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    meta: dict[str, str] = {}
    body: list[str] = []
    for line in lines:
        m = _META_LINE_RE.match(line)
        if m:
            meta[m.group(1).strip().lower()] = m.group(2).strip()
        else:
            body.append(line)
    return meta, body


def _fallback_switch_ber_profile(
    bundle: ProfileBundle,
    lane_hint: int | None,
    text: str,
) -> str:
    if lane_hint is None:
        m_cr = _CR_LANE_HINT_RE.search(text)
        if m_cr:
            lane_hint = int(m_cr.group(1))
        else:
            fpp_lanes = re.findall(r"\bfpp\d+\[(\d+)\]\s*:", text, re.I)
            if fpp_lanes:
                lane_hint = len(set(fpp_lanes))
            else:
                prbs_lanes = re.findall(r"^\s*\|\s*\d+\s*:\s*(\d+)\s*:", text, re.M)
                if prbs_lanes:
                    lane_hint = len(set(prbs_lanes))

    preferred_by_lanes = {8: "800G-DR8", 4: "400G-DR4"}
    if lane_hint in preferred_by_lanes and preferred_by_lanes[lane_hint] in bundle.profiles:
        return preferred_by_lanes[lane_hint]
    if lane_hint is not None:
        for name, prof in bundle.profiles.items():
            if prof.lane_count == lane_hint:
                return name
    if "800G-DR8" in bundle.profiles:
        return "800G-DR8"
    return next(iter(bundle.profiles))


def _resolve_profile_name(
    bundle: ProfileBundle,
    explicit_profile: str | None,
    meta: dict[str, str],
    text: str,
    link_id: str,
    *,
    parser_format: str = "",
) -> str:
    candidate = explicit_profile or meta.get("profile")
    if candidate:
        norm = candidate.strip()
        if norm in bundle.profiles:
            return norm
        for pat, canonical in _PROFILE_PATTERNS:
            if pat.search(norm) and canonical in bundle.profiles:
                return canonical
        if parser_format == "switch_ber":
            m_cr = _CR_LANE_HINT_RE.search(norm)
            if m_cr:
                return _fallback_switch_ber_profile(bundle, int(m_cr.group(1)), text)
        raise TelemetryParseError(
            "unknown_profile", f"unknown transceiver profile: {norm!r}", link_id
        )

    matches: list[str] = []
    for pat, canonical in _PROFILE_PATTERNS:
        if pat.search(text) and canonical in bundle.profiles and canonical not in matches:
            matches.append(canonical)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise TelemetryParseError(
            "ambiguous_profile",
            f"multiple transceiver profiles detected in telemetry: {', '.join(matches)}",
            link_id,
        )
    if parser_format == "switch_ber":
        return _fallback_switch_ber_profile(bundle, None, text)
    raise TelemetryParseError(
        "missing_profile", "transceiver profile not declared or recognized", link_id
    )


def detect_parser_format(text: str) -> str:
    """Auto-detect whether text matches ethtool, eos, mlxlink, or switch_ber output."""
    normalized = _normalize_console_capture(text)
    if re.search(
        r"Laser\s+bias\s+current|Receiver\s+signal\s+average\s+optical\s+power",
        normalized,
        re.I,
    ):
        return "ethtool"
    if re.search(r"Module\s+temperature\s*:.*degrees\s*C", normalized, re.I):
        return "ethtool"
    if re.search(
        r"Raw\s+Physical\s+BER|Effective\s+Physical\s+BER|TX\s+Bias\s+Current\s*\[",
        normalized,
        re.I,
    ):
        return "mlxlink"
    if re.search(
        r"\bfpp\d+\[\d+\]\s*:|\bfpp\d+\(\s*\d+\s*\)"
        r"|\|\s*\d+\s*:\s*\d+\s*:[^|\n]*:\s*PRBS\d*\s*:"
        r"|\bSFP\s+test\s+all\b",
        normalized,
        re.I,
    ):
        return "switch_ber"
    if re.search(r"Bias\s*\(mA\)|show\s+interfaces\s+transceiver\s+dom", normalized, re.I):
        return "eos"
    if re.search(r"^\s*(?:Ethernet|Et)\d+/\d+", normalized, re.I | re.M):
        return "eos"
    raise TelemetryParseError(
        "unrecognized_format",
        "unable to auto-detect telemetry format (ethtool, eos, mlxlink, switch_ber)",
    )


def _validate_and_order_lanes(
    raw_lanes: dict[int, LaneDOM],
    expected_count: int,
    link_id: str,
    *,
    allow_zero_based: bool = False,
) -> tuple[LaneDOM, ...]:
    if not raw_lanes:
        raise TelemetryParseError("missing_lanes", "no optical lanes found in telemetry", link_id)

    indices = sorted(raw_lanes.keys())
    if allow_zero_based and indices[0] == 0:
        expected = list(range(0, expected_count))
        if len(indices) != expected_count:
            raise TelemetryParseError(
                "lane_count_mismatch",
                f"expected {expected_count} lanes, got {len(indices)} ({indices})",
                link_id,
            )
        if indices != expected:
            raise TelemetryParseError(
                "gapped_lanes", f"expected contiguous lanes {expected}, got {indices}", link_id
            )
        return tuple(
            LaneDOM(
                lane=idx + 1,
                tx_bias_ma=raw_lanes[idx].tx_bias_ma,
                tx_dbm=raw_lanes[idx].tx_dbm,
                rx_dbm=raw_lanes[idx].rx_dbm,
                is_los=raw_lanes[idx].is_los,
                tx_los=raw_lanes[idx].tx_los,
                alarms=raw_lanes[idx].alarms,
            )
            for idx in indices
        )

    if len(indices) != expected_count:
        raise TelemetryParseError(
            "lane_count_mismatch",
            f"expected {expected_count} lanes, got {len(indices)} ({indices})",
            link_id,
        )
    expected = list(range(1, expected_count + 1))
    if indices != expected:
        raise TelemetryParseError(
            "gapped_lanes", f"expected contiguous lanes {expected}, got {indices}", link_id
        )
    return tuple(raw_lanes[idx] for idx in expected)


def _apply_meta_fec(base: FECMetrics, meta: dict[str, str], link_id: str) -> FECMetrics:
    raw_ber = base.raw_pre_fec_ber
    eff_ber = base.effective_ber
    eff_err = base.effective_physical_errors
    ucw = base.uncorrectable_cw
    delta_ucw = base.delta_uncorrectable_cw
    fcs = base.fcs_errors
    align = base.align_errors
    symbol = base.symbol_errors
    rx_err = base.rx_errors
    tx_err = base.tx_errors
    flaps = base.flap_count
    fec_type = base.fec_type

    if "pre_fec_ber" in meta and raw_ber is None:
        raw_ber = _parse_ber(meta["pre_fec_ber"], "pre_fec_ber", link_id)
    if "effective_ber" in meta and eff_ber is None:
        eff_ber = _parse_ber(
            meta["effective_ber"], "effective_ber", link_id, allow_sentinel_zero=True
        )
    if "effective_physical_errors" in meta and eff_err is None:
        eff_err = _parse_nonneg_int(
            meta["effective_physical_errors"], "effective_physical_errors", link_id
        )
    if "uncorrectable_cw" in meta and ucw is None:
        ucw = _parse_nonneg_int(meta["uncorrectable_cw"], "uncorrectable_cw", link_id)
    if "delta_uncorrectable_cw" in meta and delta_ucw is None:
        delta_ucw = _parse_nonneg_int(
            meta["delta_uncorrectable_cw"], "delta_uncorrectable_cw", link_id
        )
    if "fcs_errors" in meta and fcs is None:
        fcs = _parse_nonneg_int(meta["fcs_errors"], "fcs_errors", link_id)
    if "align_errors" in meta and align is None:
        align = _parse_nonneg_int(meta["align_errors"], "align_errors", link_id)
    if "symbol_errors" in meta and symbol is None:
        symbol = _parse_nonneg_int(meta["symbol_errors"], "symbol_errors", link_id)
    if "rx_errors" in meta and rx_err is None:
        rx_err = _parse_nonneg_int(meta["rx_errors"], "rx_errors", link_id)
    if "tx_errors" in meta and tx_err is None:
        tx_err = _parse_nonneg_int(meta["tx_errors"], "tx_errors", link_id)
    if "flap_count" in meta and flaps is None:
        flaps = _parse_nonneg_int(meta["flap_count"], "flap_count", link_id)
    if "fec_type" in meta and fec_type is None:
        fec_type = meta["fec_type"]

    return FECMetrics(
        raw_pre_fec_ber=raw_ber,
        effective_ber=eff_ber,
        effective_physical_errors=eff_err,
        uncorrectable_cw=ucw,
        delta_uncorrectable_cw=delta_ucw,
        fcs_errors=fcs,
        align_errors=align,
        symbol_errors=symbol,
        rx_errors=rx_err,
        tx_errors=tx_err,
        flap_count=flaps,
        fec_type=fec_type,
        per_lane_pre_fec_ber=base.per_lane_pre_fec_ber,
        sync_lost_lanes=base.sync_lost_lanes,
        ber_sample_count=base.ber_sample_count,
        peak_sample_index=base.peak_sample_index,
        latest_pre_fec_ber=base.latest_pre_fec_ber,
        sample_worst_bers=base.sample_worst_bers,
    )


def _build_band_override(
    values: dict[str, float], name: str, link_id: str, warnings: list[str]
) -> ThresholdBand | None:
    keys = ("low_alarm", "low_warn", "high_warn", "high_alarm")
    if not values:
        return None
    if not all(k in values for k in keys):
        present = ",".join(sorted(values.keys()))
        warnings.append(f"incomplete_threshold_override:{name}({present})")
        return None
    band = ThresholdBand(
        low_alarm=values["low_alarm"],
        low_warn=values["low_warn"],
        high_warn=values["high_warn"],
        high_alarm=values["high_alarm"],
    )
    if not (band.low_alarm < band.low_warn < band.high_warn < band.high_alarm):
        raise TelemetryParseError(
            "invalid_threshold_override",
            f"{name}: module threshold ordering invalid: {band}",
            link_id,
        )
    return band


def _parse_ethtool(
    body_lines: list[str],
    meta: dict[str, str],
    link_id: str,
    profile_name: str,
    expected_lanes: int,
    los_cutoff_dbm: float,
) -> PortTelemetry:
    temp_c: float | None = None
    vcc_v: float | None = None
    link_state = meta.get("link_state", "UP").upper()
    bias_by_lane: dict[int, float] = {}
    tx_by_lane: dict[int, tuple[float, bool]] = {}
    rx_by_lane: dict[int, tuple[float, bool]] = {}
    lane_alarms: dict[int, list[str]] = {}
    flags: list[str] = []
    warnings: list[str] = []
    thresh: dict[str, dict[str, float]] = {
        "temp": {},
        "vcc": {},
        "bias": {},
        "tx": {},
        "rx": {},
    }

    for line in body_lines:
        if not line.strip():
            continue

        m = _ETH_THRESH_RE.match(line)
        if m:
            metric_raw, side, level, val_raw = m.groups()
            corner = f"{side.lower()}_{'alarm' if level.lower() == 'alarm' else 'warn'}"
            ml = metric_raw.lower()
            if "temperature" in ml:
                tok = val_raw.split()[0]
                thresh["temp"][corner] = _parse_finite_float(
                    tok, f"threshold.temp.{corner}", link_id
                )
            elif "voltage" in ml:
                tok = val_raw.split()[0]
                thresh["vcc"][corner] = _parse_finite_float(tok, f"threshold.vcc.{corner}", link_id)
            elif "bias" in ml:
                tok = val_raw.split()[0]
                thresh["bias"][corner] = _parse_nonneg_bias(
                    tok, f"threshold.bias.{corner}", link_id
                )
            elif "output power" in ml:
                dbm, _ = parse_optical_power(
                    val_raw, f"threshold.tx.{corner}", link_id, los_cutoff_dbm=los_cutoff_dbm
                )
                thresh["tx"][corner] = dbm
            else:
                dbm, _ = parse_optical_power(
                    val_raw, f"threshold.rx.{corner}", link_id, los_cutoff_dbm=los_cutoff_dbm
                )
                thresh["rx"][corner] = dbm
            continue

        m = _ETH_TEMP_RE.match(line)
        if m:
            temp_c = _parse_finite_float(m.group(1), "temperature_c", link_id)
            continue

        m = _ETH_VCC_RE.match(line)
        if m:
            vcc_v = _parse_finite_float(m.group(1), "voltage_v", link_id)
            continue

        m = _ETH_STATE_RE.match(line)
        if m:
            link_state = m.group(1).upper()
            continue

        m = _ETH_LANE_BIAS_RE.match(line)
        if m:
            lane = int(m.group(1))
            if lane in bias_by_lane:
                raise TelemetryParseError(
                    "duplicate_lane", f"duplicate bias entry for lane {lane}", link_id
                )
            bias_by_lane[lane] = _parse_nonneg_bias(
                m.group(2), f"lane_{lane}.tx_bias_ma", link_id
            )
            continue

        m = _ETH_LANE_TX_RE.match(line)
        if m:
            lane = int(m.group(1))
            if lane in tx_by_lane:
                raise TelemetryParseError(
                    "duplicate_lane", f"duplicate tx power entry for lane {lane}", link_id
                )
            tx_by_lane[lane] = parse_optical_power(
                m.group(2), f"lane_{lane}.tx_dbm", link_id, los_cutoff_dbm=los_cutoff_dbm
            )
            continue

        m = _ETH_LANE_RX_RE.match(line)
        if m:
            lane = int(m.group(1))
            if lane in rx_by_lane:
                raise TelemetryParseError(
                    "duplicate_lane", f"duplicate rx power entry for lane {lane}", link_id
                )
            rx_by_lane[lane] = parse_optical_power(
                m.group(2), f"lane_{lane}.rx_dbm", link_id, los_cutoff_dbm=los_cutoff_dbm
            )
            continue

        m = _ETH_FLAG_RE.match(line)
        if m and m.group(2).lower() == "on":
            label = m.group(1).strip()
            flags.append(label)
            ml = re.search(r"\((?:Channel|Lane)\s*(\d+)\)", label, re.I)
            if ml:
                lane_idx = int(ml.group(1))
                lane_alarms.setdefault(lane_idx, []).append(label)

    if temp_c is None or vcc_v is None:
        raise TelemetryParseError(
            "missing_env_telemetry",
            "ethtool capture missing Module temperature or Module voltage",
            link_id,
        )

    all_lane_ids = sorted(set(bias_by_lane) | set(tx_by_lane) | set(rx_by_lane))
    raw_lanes: dict[int, LaneDOM] = {}
    for lane in all_lane_ids:
        if lane not in bias_by_lane or lane not in tx_by_lane or lane not in rx_by_lane:
            raise TelemetryParseError(
                "missing_lane_field",
                f"lane {lane} missing one or more of bias/tx/rx fields",
                link_id,
            )
        tx_dbm, tx_los = tx_by_lane[lane]
        rx_dbm, rx_los = rx_by_lane[lane]
        raw_lanes[lane] = LaneDOM(
            lane=lane,
            tx_bias_ma=bias_by_lane[lane],
            tx_dbm=tx_dbm,
            rx_dbm=rx_dbm,
            is_los=rx_los,
            tx_los=tx_los,
            alarms=tuple(lane_alarms.get(lane, ())),
        )

    lanes = _validate_and_order_lanes(raw_lanes, expected_lanes, link_id)

    overrides = ThresholdOverrides(
        temp_c=_build_band_override(thresh["temp"], "temp_c", link_id, warnings),
        vcc_v=_build_band_override(thresh["vcc"], "vcc_v", link_id, warnings),
        rx_dbm=_build_band_override(thresh["rx"], "rx_dbm", link_id, warnings),
        tx_dbm=_build_band_override(thresh["tx"], "tx_dbm", link_id, warnings),
        bias_ma=_build_band_override(thresh["bias"], "bias_ma", link_id, warnings),
    )
    if all(
        getattr(overrides, attr) is None
        for attr in ("temp_c", "vcc_v", "rx_dbm", "tx_dbm", "bias_ma")
    ):
        overrides = None

    fec = _apply_meta_fec(FECMetrics(), meta, link_id)
    return PortTelemetry(
        link_id=link_id,
        parser_format="ethtool",
        profile_name=profile_name,
        temperature_c=temp_c,
        voltage_v=vcc_v,
        lanes=lanes,
        fec=fec,
        link_state=link_state,
        overrides=overrides,
        flags=tuple(flags),
        parse_warnings=tuple(warnings),
    )


def _normalize_eos_port(name: str) -> str:
    cleaned = name.strip().lower()
    if cleaned.startswith("et") and not cleaned.startswith("ethernet"):
        return "ethernet" + cleaned[2:]
    return cleaned


def _parse_eos_counters(
    lines: list[str], link_id: str, *, target_port: str | None = None
) -> dict[str, int]:
    kv_counters: dict[str, int] = {}
    table_rows: list[tuple[str, dict[str, int]]] = []
    header_cols: list[str] | None = None

    for line in lines:
        stripped = line.strip()
        if not stripped:
            header_cols = None
            continue

        if re.match(r"^show\s+", stripped, re.I):
            header_cols = None
            continue

        m = _EOS_ERR_KV_RE.match(stripped)
        if m:
            header_cols = None
            key_raw = m.group(1).lower()
            val = _parse_nonneg_int(m.group(2), f"eos.{key_raw}", link_id)
            if "fcs" in key_raw:
                kv_counters["fcs_errors"] = val
            elif "align" in key_raw:
                kv_counters["align_errors"] = val
            elif "symbol" in key_raw:
                kv_counters["symbol_errors"] = val
            elif key_raw == "rx":
                kv_counters["rx_errors"] = val
            elif key_raw == "tx":
                kv_counters["tx_errors"] = val
            elif "uncorrectable" in key_raw:
                kv_counters["uncorrectable_cw"] = val
            elif "flap" in key_raw:
                kv_counters["flap_count"] = val
            continue

        if _EOS_ERR_TABLE_HDR_RE.search(stripped):
            header_cols = [c.lower() for c in stripped.split()]
            continue

        if header_cols is not None:
            parts = stripped.split()
            if re.match(r"^(?:Ethernet|Et)\d+", parts[0], re.I):
                if len(parts) < len(header_cols):
                    raise TelemetryParseError(
                        "malformed_counter_row",
                        f"EOS counter row for {parts[0]} has {len(parts)} cols, "
                        f"expected {len(header_cols)}",
                        link_id,
                    )
                row_counters: dict[str, int] = {}
                for col_name, tok in zip(header_cols[1:], parts[1:], strict=False):
                    if tok == "-" or tok.upper() == "N/A":
                        continue
                    ival = _parse_nonneg_int(tok, f"eos.{parts[0]}.{col_name}", link_id)
                    if "fcs" in col_name:
                        row_counters["fcs_errors"] = ival
                    elif "align" in col_name:
                        row_counters["align_errors"] = ival
                    elif "symbol" in col_name:
                        row_counters["symbol_errors"] = ival
                    elif col_name in ("rx", "rxerr", "rxerrors"):
                        row_counters["rx_errors"] = ival
                    elif col_name in ("tx", "txerr", "txerrors"):
                        row_counters["tx_errors"] = ival
                    elif "flap" in col_name:
                        row_counters["flap_count"] = ival
                    elif "uncorr" in col_name:
                        row_counters["uncorrectable_cw"] = ival
                table_rows.append((parts[0], row_counters))
            else:
                header_cols = None

    merged: dict[str, int] = {}
    if table_rows:
        norm_target = _normalize_eos_port(target_port) if target_port else None
        if norm_target is not None:
            matched = [
                row_data
                for row_port, row_data in table_rows
                if _normalize_eos_port(row_port) == norm_target
            ]
            if not matched:
                available = ", ".join(rp for rp, _ in table_rows)
                raise TelemetryParseError(
                    "port_mismatch",
                    f"EOS counter table has no row for {target_port} (found: {available})",
                    link_id,
                )
            if len(matched) > 1:
                raise TelemetryParseError(
                    "duplicate_counter_port",
                    f"EOS counter table has duplicate rows for {target_port}",
                    link_id,
                )
            merged.update(matched[0])
        elif len(table_rows) == 1:
            merged.update(table_rows[0][1])
        else:
            available = ", ".join(rp for rp, _ in table_rows)
            raise TelemetryParseError(
                "ambiguous_counter_port",
                f"EOS counter table has multiple rows ({available}) with no target port",
                link_id,
            )

    merged.update(kv_counters)
    return merged


def _parse_eos(
    body_lines: list[str],
    meta: dict[str, str],
    link_id: str,
    profile_name: str,
    expected_lanes: int,
    los_cutoff_dbm: float,
) -> PortTelemetry:
    temp_c: float | None = None
    vcc_v: float | None = None
    link_state = meta.get("link_state", "UP").upper()
    dom_port_name: str | None = meta.get("port")
    raw_lanes: dict[int, LaneDOM] = {}
    in_dom_table = False

    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _EOS_ERR_TABLE_HDR_RE.search(stripped):
            in_dom_table = False
            continue
        if re.match(r"^show\s+interfaces\s+counters\s+errors", stripped, re.I):
            in_dom_table = False
            continue
        if re.match(r"^show\s+interfaces\s+transceiver\s+dom", stripped, re.I):
            continue
        if re.match(r"^Ch\s+Bias\s*\(mA\)", stripped, re.I):
            in_dom_table = True
            continue
        if re.match(r"^-+$", stripped):
            continue

        m = _EOS_TEMP_KV_RE.match(stripped)
        if m:
            temp_c = _parse_finite_float(m.group(1), "temperature_c", link_id)
            continue
        m = _EOS_VCC_KV_RE.match(stripped)
        if m:
            vcc_v = _parse_finite_float(m.group(1), "voltage_v", link_id)
            continue
        m = _ETH_STATE_RE.match(stripped)
        if m:
            link_state = m.group(1).upper()
            continue

        m = _EOS_PORT_ENV_ROW_RE.match(stripped)
        if m and temp_c is None and vcc_v is None and not in_dom_table:
            if dom_port_name is None:
                dom_port_name = m.group(1)
            temp_c = _parse_finite_float(m.group(2), "temperature_c", link_id)
            vcc_v = _parse_finite_float(m.group(3), "voltage_v", link_id)
            continue

        m = _EOS_PORT_HEADER_RE.match(stripped)
        if m:
            if dom_port_name is None:
                dom_port_name = m.group(1)
            continue

        if in_dom_table:
            m = _EOS_LANE_ROW_RE.match(stripped)
            if m:
                lane = int(m.group(1))
                if lane in raw_lanes:
                    raise TelemetryParseError(
                        "duplicate_lane", f"duplicate EOS DOM entry for lane {lane}", link_id
                    )
                bias_ma = _parse_nonneg_bias(m.group(2), f"lane_{lane}.tx_bias_ma", link_id)
                tx_dbm, tx_los = parse_optical_power(
                    m.group(3), f"lane_{lane}.tx_dbm", link_id, los_cutoff_dbm=los_cutoff_dbm
                )
                rx_dbm, rx_los = parse_optical_power(
                    m.group(4), f"lane_{lane}.rx_dbm", link_id, los_cutoff_dbm=los_cutoff_dbm
                )
                raw_lanes[lane] = LaneDOM(
                    lane=lane,
                    tx_bias_ma=bias_ma,
                    tx_dbm=tx_dbm,
                    rx_dbm=rx_dbm,
                    is_los=rx_los,
                    tx_los=tx_los,
                )
                continue

    if temp_c is None or vcc_v is None:
        raise TelemetryParseError(
            "missing_env_telemetry",
            "EOS DOM capture missing Temperature or Voltage",
            link_id,
        )

    lanes = _validate_and_order_lanes(raw_lanes, expected_lanes, link_id)
    counters = _parse_eos_counters(body_lines, link_id, target_port=dom_port_name)
    fec = _apply_meta_fec(
        FECMetrics(
            uncorrectable_cw=counters.get("uncorrectable_cw"),
            fcs_errors=counters.get("fcs_errors"),
            align_errors=counters.get("align_errors"),
            symbol_errors=counters.get("symbol_errors"),
            rx_errors=counters.get("rx_errors"),
            tx_errors=counters.get("tx_errors"),
            flap_count=counters.get("flap_count"),
        ),
        meta,
        link_id,
    )
    return PortTelemetry(
        link_id=link_id,
        parser_format="eos",
        profile_name=profile_name,
        temperature_c=temp_c,
        voltage_v=vcc_v,
        lanes=lanes,
        fec=fec,
        link_state=link_state,
        port_name=dom_port_name,
    )


def _split_lane_list(raw: str) -> list[str]:
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _parse_mlxlink(
    body_lines: list[str],
    meta: dict[str, str],
    link_id: str,
    profile_name: str,
    expected_lanes: int,
    los_cutoff_dbm: float,
) -> PortTelemetry:
    temp_c: float | None = None
    vcc_v: float | None = None
    link_state = meta.get("link_state", "UP").upper()
    speed: str | None = None
    fec_type: str | None = None
    raw_ber: float | None = None
    eff_ber: float | None = None
    eff_err: int | None = None
    ucw: int | None = None
    flaps: int | None = None
    width: int | None = None
    module_serial: str | None = _clean_module_serial(meta.get("module_serial"))
    pf_index: int | None = (
        _parse_nonneg_int(meta["pf_index"], "pf_index", link_id) if "pf_index" in meta else None
    )
    warnings: list[str] = []

    bias_by_lane: dict[int, float] = {}
    tx_by_lane: dict[int, tuple[float, bool]] = {}
    rx_by_lane: dict[int, tuple[float, bool]] = {}

    for line in body_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("-"):
            continue
        m = _MLX_KV_RE.match(stripped)
        if not m:
            continue
        key_raw, val_raw = m.group(1).strip(), m.group(2).strip()
        key_l = key_raw.lower()

        if key_l in ("state", "physical state", "link state"):
            if key_l == "state" or link_state == "UP":
                v_up = val_raw.upper()
                link_state = "UP" if v_up in ("ACTIVE", "LINKUP", "UP") else v_up
            continue
        if key_l == "speed":
            speed = val_raw
            continue
        if key_l == "width":
            mw = re.match(r"^(\d+)", val_raw)
            if mw:
                width = int(mw.group(1))
            continue
        if key_l == "fec":
            fec_type = val_raw
            continue
        if key_l in ("module serial number", "serial number"):
            cleaned_sn = _clean_module_serial(val_raw)
            if cleaned_sn is None:
                warnings.append("missing_or_invalid_module_serial")
            else:
                module_serial = cleaned_sn
            continue
        if key_l in ("pf", "pf index"):
            mpf = re.search(r"(\d+)", val_raw)
            if not mpf:
                raise TelemetryParseError(
                    "invalid_integer", f"pf_index: expected integer, got {val_raw!r}", link_id
                )
            pf_index = int(mpf.group(1))
            continue
        if key_l.startswith("temperature"):
            tok = val_raw.split()[0]
            temp_c = _parse_finite_float(tok, "temperature_c", link_id)
            continue
        if key_l.startswith("voltage"):
            tok = val_raw.split()[0]
            v = _parse_finite_float(tok, "voltage_v", link_id)
            if "mv" in key_l or re.search(r"\bmV\b", val_raw):
                v /= 1000.0
            vcc_v = v
            continue
        if key_l in ("raw physical ber", "raw ber"):
            parsed_raw = _parse_ber(val_raw.split()[0], "raw_pre_fec_ber", link_id)
            if 0.0 < parsed_raw <= 1e-200:
                raw_ber = None
                warnings.append("raw_ber_floor_sentinel_excluded")
            else:
                raw_ber = parsed_raw
            continue
        if key_l in ("effective physical ber", "effective ber"):
            eff_ber = _parse_ber(
                val_raw.split()[0], "effective_ber", link_id, allow_sentinel_zero=True
            )
            continue
        if key_l == "effective physical errors":
            eff_err = _parse_nonneg_int(val_raw, "effective_physical_errors", link_id)
            continue
        if key_l in ("uncorrectable codewords", "uncorrectable cw"):
            ucw = _parse_nonneg_int(val_raw, "uncorrectable_cw", link_id)
            continue
        if key_l in ("link flap count", "flaps", "link flaps"):
            flaps = _parse_nonneg_int(val_raw, "flap_count", link_id)
            continue

        ml = _MLX_LANE_KEY_RE.match(key_raw)
        if ml:
            metric = ml.group(1).lower()
            explicit_lane = ml.group(2)
            unit_m = _MLX_UNIT_IN_KEY_RE.search(key_raw)
            unit = unit_m.group(1).strip() if unit_m else ("mA" if "bias" in metric else "dBm")

            if explicit_lane is not None:
                lane = int(explicit_lane)
                if "bias" in metric:
                    if lane in bias_by_lane:
                        raise TelemetryParseError(
                            "duplicate_lane", f"duplicate bias entry for lane {lane}", link_id
                        )
                    tok = val_raw.split()[0]
                    bias_by_lane[lane] = _parse_nonneg_bias(
                        tok, f"lane_{lane}.tx_bias_ma", link_id
                    )
                elif "tx power" in metric:
                    if lane in tx_by_lane:
                        raise TelemetryParseError(
                            "duplicate_lane", f"duplicate tx power entry for lane {lane}", link_id
                        )
                    tx_by_lane[lane] = parse_optical_power(
                        val_raw,
                        f"lane_{lane}.tx_dbm",
                        link_id,
                        default_unit=unit,
                        los_cutoff_dbm=los_cutoff_dbm,
                    )
                else:
                    if lane in rx_by_lane:
                        raise TelemetryParseError(
                            "duplicate_lane", f"duplicate rx power entry for lane {lane}", link_id
                        )
                    rx_by_lane[lane] = parse_optical_power(
                        val_raw,
                        f"lane_{lane}.rx_dbm",
                        link_id,
                        default_unit=unit,
                        los_cutoff_dbm=los_cutoff_dbm,
                    )
            else:
                tokens = _split_lane_list(val_raw)
                if not tokens:
                    raise TelemetryParseError(
                        "missing_lanes", f"{key_raw}: empty lane list", link_id
                    )
                for idx, tok in enumerate(tokens, start=1):
                    if "bias" in metric:
                        if idx in bias_by_lane:
                            raise TelemetryParseError(
                                "duplicate_lane", f"duplicate bias entry for lane {idx}", link_id
                            )
                        bias_by_lane[idx] = _parse_nonneg_bias(
                            tok.split()[0], f"lane_{idx}.tx_bias_ma", link_id
                        )
                    elif "tx power" in metric:
                        if idx in tx_by_lane:
                            raise TelemetryParseError(
                                "duplicate_lane",
                                f"duplicate tx power entry for lane {idx}",
                                link_id,
                            )
                        tx_by_lane[idx] = parse_optical_power(
                            tok,
                            f"lane_{idx}.tx_dbm",
                            link_id,
                            default_unit=unit,
                            los_cutoff_dbm=los_cutoff_dbm,
                        )
                    else:
                        if idx in rx_by_lane:
                            raise TelemetryParseError(
                                "duplicate_lane",
                                f"duplicate rx power entry for lane {idx}",
                                link_id,
                            )
                        rx_by_lane[idx] = parse_optical_power(
                            tok,
                            f"lane_{idx}.rx_dbm",
                            link_id,
                            default_unit=unit,
                            los_cutoff_dbm=los_cutoff_dbm,
                        )

    is_secondary_pf = pf_index is not None and pf_index > 0 and module_serial is not None
    any_lane_dom = bool(bias_by_lane or tx_by_lane or rx_by_lane)

    if is_secondary_pf and not any_lane_dom and (temp_c is None or vcc_v is None):
        has_dom = False
        lanes: tuple[LaneDOM, ...] = ()
        temp_c = None
        vcc_v = None
    else:
        has_dom = True
        if temp_c is None or vcc_v is None:
            raise TelemetryParseError(
                "missing_env_telemetry",
                "mlxlink capture missing Temperature or Voltage",
                link_id,
            )
        if width is not None and width != expected_lanes:
            raise TelemetryParseError(
                "lane_count_mismatch",
                f"mlxlink Width {width}x does not match profile lane_count {expected_lanes}",
                link_id,
            )

        all_lane_ids = sorted(set(bias_by_lane) | set(tx_by_lane) | set(rx_by_lane))
        raw_lanes: dict[int, LaneDOM] = {}
        for lane in all_lane_ids:
            if lane not in bias_by_lane or lane not in tx_by_lane or lane not in rx_by_lane:
                raise TelemetryParseError(
                    "missing_lane_field",
                    f"lane {lane} missing one or more of bias/tx/rx fields",
                    link_id,
                )
            tx_dbm, tx_los = tx_by_lane[lane]
            rx_dbm, rx_los = rx_by_lane[lane]
            raw_lanes[lane] = LaneDOM(
                lane=lane,
                tx_bias_ma=bias_by_lane[lane],
                tx_dbm=tx_dbm,
                rx_dbm=rx_dbm,
                is_los=rx_los,
                tx_los=tx_los,
            )

        lanes = _validate_and_order_lanes(
            raw_lanes, expected_lanes, link_id, allow_zero_based=True
        )

    fec = _apply_meta_fec(
        FECMetrics(
            raw_pre_fec_ber=raw_ber,
            effective_ber=eff_ber,
            effective_physical_errors=eff_err,
            uncorrectable_cw=ucw,
            flap_count=flaps,
            fec_type=fec_type,
        ),
        meta,
        link_id,
    )
    return PortTelemetry(
        link_id=link_id,
        parser_format="mlxlink",
        profile_name=profile_name,
        temperature_c=temp_c,
        voltage_v=vcc_v,
        lanes=lanes,
        fec=fec,
        link_state=link_state,
        speed=speed,
        parse_warnings=tuple(warnings),
        module_serial=module_serial,
        pf_index=pf_index,
        has_dom=has_dom,
    )


def _parse_switch_ber(
    body_lines: list[str],
    meta: dict[str, str],
    link_id: str,
    profile_name: str,
) -> PortTelemetry:
    link_state = meta.get("link_state", "UP").upper()
    speed: str | None = None
    port_name: str | None = meta.get("port")
    fec_type: str | None = None
    media_type = meta.get("media_type", "OPTICAL").upper()
    module_serial: str | None = _clean_module_serial(meta.get("module_serial"))
    saw_invalid_serial = False
    eeprom_read_error: str | None = None
    parsed_temp: float | None = None
    warnings: list[str] = []

    sfp_pass_indices = [i for i, ln in enumerate(body_lines) if _SW_SFP_PASS_RE.match(ln)]
    if len(sfp_pass_indices) > 1:
        warnings.append("multiple_sfp_passes_used_last")
    skip_sfp_start = sfp_pass_indices[0] if len(sfp_pass_indices) > 1 else -1
    skip_sfp_end = sfp_pass_indices[-1] if len(sfp_pass_indices) > 1 else -1

    samples: list[dict[int, float | None]] = []
    current_sample: dict[int, float | None] = {}
    saw_boundary = False
    raw_sync_lost: set[int] = set()

    def _record_lane_ber(raw_lane: int, val: float | None, kind: str) -> None:
        nonlocal current_sample, saw_boundary
        if raw_lane in current_sample:
            if saw_boundary and raw_lane == min(current_sample):
                samples.append(current_sample)
                current_sample = {}
                saw_boundary = False
            else:
                raise TelemetryParseError(
                    "duplicate_lane", f"duplicate {kind} entry for lane {raw_lane}", link_id
                )
        else:
            saw_boundary = False
        current_sample[raw_lane] = val

    for idx, line in enumerate(body_lines):
        stripped = line.strip()
        if not stripped:
            continue

        if _SW_SAMPLE_HDR_RE.match(stripped):
            if current_sample:
                samples.append(current_sample)
                current_sample = {}
            saw_boundary = True
            continue

        if _SW_SEP_LINE_RE.match(stripped):
            if current_sample:
                saw_boundary = True
            continue

        # PRBS pipe-table row: | 27 : 0 : ISG11 : 5 : PRBS31 : 0 : LINK_DOWN : 0.0 : FAIL |
        m_prbs = _SW_PRBS_ROW_RE.match(stripped)
        if m_prbs:
            parts = [p.strip() for p in m_prbs.group(1).split(":")]
            if len(parts) >= 8 and parts[0].isdigit() and parts[1].isdigit():
                if port_name is None:
                    port_name = f"Port {parts[0]}"
                raw_lane = int(parts[1])
                sync_status = parts[6].upper()
                ber_tok = parts[7]
                if sync_status in _SYNC_LOST_STATES:
                    _record_lane_ber(raw_lane, None, "PRBS")
                    raw_sync_lost.add(raw_lane)
                else:
                    ber_val = _parse_ber(ber_tok, f"lane_{raw_lane}.pre_fec_ber", link_id)
                    _record_lane_ber(raw_lane, ber_val, "PRBS")
            continue

        # Ignore metadata from earlier SFP test all passes when multiple passes exist.
        if skip_sfp_start <= idx < skip_sfp_end:
            continue

        m_eeprom_err = _SW_EEPROM_ERR_RE.search(stripped)
        if m_eeprom_err:
            ret_num = next(g for g in m_eeprom_err.groups() if g is not None)
            eeprom_read_error = f"ret={ret_num}"
            continue

        m_fpp_hdr = _SW_FPP_HDR_RE.match(stripped)
        if m_fpp_hdr:
            port_name = m_fpp_hdr.group(1)
            state_tok = m_fpp_hdr.group(2).upper()
            link_state = "UP" if state_tok in ("UP", "ACTIVE", "LINKUP") else state_tok
            speed = m_fpp_hdr.group(4)
            tail = m_fpp_hdr.group(5)
            m_fec = _SW_FEC_TOKEN_RE.search(tail)
            if m_fec:
                fec_type = m_fec.group(1)
            if _DAC_MEDIA_RE.search(tail):
                media_type = "DAC"
            elif _AOC_MEDIA_RE.search(tail):
                media_type = "AOC"
            continue

        m_fpp_ber = _SW_FPP_BER_RE.match(stripped)
        if m_fpp_ber:
            if port_name is None:
                port_name = m_fpp_ber.group(1)
            raw_lane = int(m_fpp_ber.group(2))
            val_tok = m_fpp_ber.group(3)
            if val_tok.upper() in _SYNC_LOST_STATES:
                _record_lane_ber(raw_lane, None, "BER")
                raw_sync_lost.add(raw_lane)
            else:
                ber_val = _parse_ber(val_tok, f"lane_{raw_lane}.pre_fec_ber", link_id)
                _record_lane_ber(raw_lane, ber_val, "BER")
            continue

        m_port = _SW_PORT_PREFIX_RE.match(stripped)
        if m_port and port_name is None:
            port_name = m_port.group(1)

        m_sn = _SW_SERIAL_RE.search(stripped)
        if m_sn:
            cleaned = _clean_module_serial(m_sn.group(1))
            if cleaned is None:
                module_serial = None
                saw_invalid_serial = True
            else:
                module_serial = cleaned
                saw_invalid_serial = False

        m_med = _SW_MEDIA_RE.search(stripped)
        if m_med:
            med_val = m_med.group(1)
            if _DAC_MEDIA_RE.search(med_val):
                media_type = "DAC"
            elif _AOC_MEDIA_RE.search(med_val):
                media_type = "AOC"
            else:
                media_type = "OPTICAL"

        m_part = _SW_PART_RE.search(stripped)
        if m_part and media_type == "OPTICAL":
            part_val = m_part.group(1)
            if _DAC_MEDIA_RE.search(part_val):
                media_type = "DAC"
            elif _AOC_MEDIA_RE.search(part_val):
                media_type = "AOC"

        m_temp = _SW_TEMP_RE.search(stripped)
        if m_temp:
            parsed_temp = _parse_finite_float(m_temp.group(1), "temperature_c", link_id)

    if current_sample:
        samples.append(current_sample)

    if not samples:
        raise TelemetryParseError(
            "missing_lanes", "no switch_ber lane BER readings found in telemetry", link_id
        )

    if eeprom_read_error is not None:
        warnings.append("eeprom_read_error")

    if module_serial is None or saw_invalid_serial:
        warnings.append("missing_or_invalid_module_serial")

    indices = sorted({lane for sample in samples for lane in sample})
    if indices[0] == 0:
        expected = list(range(0, len(indices)))
        if indices != expected:
            raise TelemetryParseError(
                "gapped_lanes", f"expected contiguous lanes {expected}, got {indices}", link_id
            )
        sync_lost = tuple(i + 1 for i in sorted(raw_sync_lost))
    else:
        expected = list(range(1, len(indices) + 1))
        if indices != expected:
            raise TelemetryParseError(
                "gapped_lanes", f"expected contiguous lanes {expected}, got {indices}", link_id
            )
        sync_lost = tuple(sorted(raw_sync_lost))

    per_lane_list: list[float | None] = []
    for lane_idx in indices:
        lane_vals = [s[lane_idx] for s in samples if lane_idx in s and s[lane_idx] is not None]
        per_lane_list.append(max(lane_vals) if lane_vals else None)
    per_lane_ber = tuple(per_lane_list)

    sample_worst_list: list[float | None] = []
    for sample in samples:
        s_finite = [b for b in sample.values() if b is not None]
        sample_worst_list.append(max(s_finite) if s_finite else None)
    sample_worst_bers = tuple(sample_worst_list)

    peak_ber: float | None = None
    peak_sample_index: int | None = None
    for s_idx, s_worst in enumerate(sample_worst_bers, start=1):
        if s_worst is not None and (peak_ber is None or s_worst > peak_ber):
            peak_ber = s_worst
            peak_sample_index = s_idx
    latest_ber = sample_worst_bers[-1]

    if media_type == "DAC":
        temperature_c: float | None = None
    else:
        temperature_c = parsed_temp if (parsed_temp is not None and parsed_temp > 0.0) else None

    fec = _apply_meta_fec(
        FECMetrics(
            raw_pre_fec_ber=peak_ber,
            fec_type=fec_type,
            per_lane_pre_fec_ber=per_lane_ber,
            sync_lost_lanes=sync_lost,
            ber_sample_count=len(samples),
            peak_sample_index=peak_sample_index,
            latest_pre_fec_ber=latest_ber,
            sample_worst_bers=sample_worst_bers,
        ),
        meta,
        link_id,
    )
    return PortTelemetry(
        link_id=link_id,
        parser_format="switch_ber",
        profile_name=profile_name,
        temperature_c=temperature_c,
        voltage_v=None,
        lanes=(),
        fec=fec,
        link_state=link_state,
        speed=speed,
        port_name=port_name,
        parse_warnings=tuple(warnings),
        media_type=media_type,
        module_serial=module_serial,
        has_dom=False,
        eeprom_read_error=eeprom_read_error,
    )


def apply_baseline(telemetry: PortTelemetry, baseline_path: Path) -> PortTelemetry:
    """Apply baseline counter/thermal/bias snapshot (EOS text or JSON) to compute deltas."""
    raw_text = _read_bounded_utf8(baseline_path, telemetry.link_id, error_prefix="baseline_")
    stripped = raw_text.lstrip()
    base_temp_c: float | None = None
    base_lane_bias: list[float] | None = None

    if stripped.startswith("{"):
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise TelemetryParseError(
                "invalid_baseline", f"invalid baseline JSON: {exc}", telemetry.link_id
            ) from exc
        if not isinstance(loaded, dict):
            raise TelemetryParseError(
                "invalid_baseline", "baseline JSON must be an object", telemetry.link_id
            )
        base_counters: dict[str, int] = {}
        for key in (
            "uncorrectable_cw",
            "fcs_errors",
            "align_errors",
            "symbol_errors",
            "rx_errors",
            "tx_errors",
            "flap_count",
        ):
            if key in loaded:
                val = loaded[key]
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    raise TelemetryParseError(
                        "invalid_baseline",
                        f"baseline field {key!r} must be a non-negative int",
                        telemetry.link_id,
                    )
                base_counters[key] = val

        if "temperature_c" in loaded:
            raw_t = loaded["temperature_c"]
            if (
                isinstance(raw_t, bool)
                or not isinstance(raw_t, (int, float))
                or not math.isfinite(float(raw_t))
            ):
                raise TelemetryParseError(
                    "invalid_baseline",
                    "baseline field 'temperature_c' must be a finite number",
                    telemetry.link_id,
                )
            base_temp_c = float(raw_t)

        if "lane_bias_ma" in loaded:
            raw_b = loaded["lane_bias_ma"]
            if not isinstance(raw_b, list) or not raw_b:
                raise TelemetryParseError(
                    "invalid_baseline",
                    "baseline field 'lane_bias_ma' must be a non-empty list of numbers",
                    telemetry.link_id,
                )
            parsed_bias: list[float] = []
            for item in raw_b:
                if (
                    isinstance(item, bool)
                    or not isinstance(item, (int, float))
                    or not math.isfinite(float(item))
                    or float(item) < 0.0
                ):
                    raise TelemetryParseError(
                        "invalid_baseline",
                        "baseline 'lane_bias_ma' entries must be finite non-negative numbers",
                        telemetry.link_id,
                    )
                parsed_bias.append(float(item))
            base_lane_bias = parsed_bias
    else:
        base_counters = _parse_eos_counters(
            raw_text.splitlines(), telemetry.link_id, target_port=telemetry.port_name
        )

    warnings = list(telemetry.parse_warnings)

    thermal_drift_c_delta = telemetry.thermal_drift_c_delta
    if base_temp_c is not None and telemetry.temperature_c is not None:
        thermal_drift_c_delta = round(telemetry.temperature_c - base_temp_c, 4)
        if thermal_drift_c_delta > 15.0:
            warnings.append("high_thermal_delta_from_cold_baseline")

    max_bias_delta_ma = telemetry.max_bias_delta_ma
    if base_lane_bias is not None and telemetry.has_dom and telemetry.lanes:
        if len(base_lane_bias) != len(telemetry.lanes):
            raise TelemetryParseError(
                "invalid_baseline",
                f"baseline 'lane_bias_ma' length {len(base_lane_bias)} does not match "
                f"lane count {len(telemetry.lanes)}",
                telemetry.link_id,
            )
        max_bias_delta_ma = round(
            max(
                abs(lane.tx_bias_ma - b_val)
                for lane, b_val in zip(telemetry.lanes, base_lane_bias, strict=True)
            ),
            4,
        )
        if max_bias_delta_ma > 10.0:
            warnings.append("high_bias_drift_from_cold_baseline")

    def _delta(cur: int | None, key: str) -> int | None:
        if cur is None or key not in base_counters:
            return cur
        prev = base_counters[key]
        if cur < prev:
            warnings.append(f"counter_reset:{key}")
            return 0
        return cur - prev

    cur_fec = telemetry.fec
    delta_ucw = cur_fec.delta_uncorrectable_cw
    if cur_fec.uncorrectable_cw is not None and "uncorrectable_cw" in base_counters:
        prev = base_counters["uncorrectable_cw"]
        if cur_fec.uncorrectable_cw < prev:
            warnings.append("counter_reset:uncorrectable_cw")
            delta_ucw = 0
        else:
            delta_ucw = cur_fec.uncorrectable_cw - prev

    updated_fec = FECMetrics(
        raw_pre_fec_ber=cur_fec.raw_pre_fec_ber,
        effective_ber=cur_fec.effective_ber,
        effective_physical_errors=cur_fec.effective_physical_errors,
        uncorrectable_cw=cur_fec.uncorrectable_cw,
        delta_uncorrectable_cw=delta_ucw,
        fcs_errors=_delta(cur_fec.fcs_errors, "fcs_errors"),
        align_errors=_delta(cur_fec.align_errors, "align_errors"),
        symbol_errors=_delta(cur_fec.symbol_errors, "symbol_errors"),
        rx_errors=_delta(cur_fec.rx_errors, "rx_errors"),
        tx_errors=_delta(cur_fec.tx_errors, "tx_errors"),
        flap_count=_delta(cur_fec.flap_count, "flap_count"),
        fec_type=cur_fec.fec_type,
        per_lane_pre_fec_ber=cur_fec.per_lane_pre_fec_ber,
        sync_lost_lanes=cur_fec.sync_lost_lanes,
        ber_sample_count=cur_fec.ber_sample_count,
        peak_sample_index=cur_fec.peak_sample_index,
        latest_pre_fec_ber=cur_fec.latest_pre_fec_ber,
        sample_worst_bers=cur_fec.sample_worst_bers,
    )
    return PortTelemetry(
        link_id=telemetry.link_id,
        parser_format=telemetry.parser_format,
        profile_name=telemetry.profile_name,
        temperature_c=telemetry.temperature_c,
        voltage_v=telemetry.voltage_v,
        lanes=telemetry.lanes,
        fec=updated_fec,
        link_state=telemetry.link_state,
        speed=telemetry.speed,
        port_name=telemetry.port_name,
        overrides=telemetry.overrides,
        flags=telemetry.flags,
        parse_warnings=tuple(warnings),
        media_type=telemetry.media_type,
        module_serial=telemetry.module_serial,
        pf_index=telemetry.pf_index,
        has_dom=telemetry.has_dom,
        thermal_drift_c_delta=thermal_drift_c_delta,
        max_bias_delta_ma=max_bias_delta_ma,
        eeprom_read_error=telemetry.eeprom_read_error,
    )


def parse_telemetry_text(
    text: str,
    bundle: ProfileBundle,
    *,
    link_id: str,
    parser_format: str = "auto",
    profile_name: str | None = None,
) -> PortTelemetry:
    """Parse raw telemetry text into a normalized PortTelemetry record."""
    encoded_len = len(text.encode("utf-8"))
    if encoded_len > MAX_INPUT_BYTES:
        raise TelemetryParseError(
            "input_too_large",
            f"telemetry size {encoded_len} exceeds {MAX_INPUT_BYTES} byte limit",
            link_id,
        )
    if not text.strip():
        raise TelemetryParseError("empty_input", "telemetry capture is empty", link_id)

    normalized_text = _normalize_console_capture(text)
    meta, body_lines = _extract_metadata(normalized_text.splitlines())
    effective_link_id = meta.get("link_id", link_id)
    body_text = "\n".join(body_lines)
    if not body_text.strip():
        raise TelemetryParseError("empty_input", "telemetry body is empty", effective_link_id)

    fmt = parser_format.lower()
    if fmt == "auto":
        fmt = meta.get("parser", "").lower() or detect_parser_format(body_text)
    if fmt not in ("ethtool", "eos", "mlxlink", "switch_ber"):
        raise TelemetryParseError(
            "unsupported_parser", f"unsupported parser format: {fmt!r}", effective_link_id
        )

    resolved_profile = _resolve_profile_name(
        bundle, profile_name, meta, body_text, effective_link_id, parser_format=fmt
    )
    profile = bundle.profiles[resolved_profile]
    los_cutoff = bundle.fec_policy.los_dbm_threshold

    if fmt == "ethtool":
        return _parse_ethtool(
            body_lines, meta, effective_link_id, resolved_profile, profile.lane_count, los_cutoff
        )
    if fmt == "eos":
        return _parse_eos(
            body_lines, meta, effective_link_id, resolved_profile, profile.lane_count, los_cutoff
        )
    if fmt == "switch_ber":
        return _parse_switch_ber(body_lines, meta, effective_link_id, resolved_profile)
    return _parse_mlxlink(
        body_lines, meta, effective_link_id, resolved_profile, profile.lane_count, los_cutoff
    )


def parse_telemetry_file(
    path: Path,
    bundle: ProfileBundle,
    *,
    parser_format: str = "auto",
    profile_name: str | None = None,
    baseline_path: Path | None = None,
) -> PortTelemetry:
    """Read and parse a telemetry capture file with a bounded 10 MiB safety cap."""
    link_id = path.stem
    text = _read_bounded_utf8(path, link_id)

    telemetry = parse_telemetry_text(
        text,
        bundle,
        link_id=link_id,
        parser_format=parser_format,
        profile_name=profile_name,
    )
    if baseline_path is not None:
        telemetry = apply_baseline(telemetry, baseline_path)
    return telemetry
