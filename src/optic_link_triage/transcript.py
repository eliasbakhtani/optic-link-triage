"""Multi-port switch console transcript parsing, port extraction, and EEPROM fallback."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from .engine import (
    _DOWN_STATES,
    EXIT_ESCALATE,
    EXIT_PASS,
    evaluate_telemetry,
    incomplete_telemetry_verdict,
)
from .models import PortTelemetry, PortVerdict, ProfileBundle
from .parsers import (
    _AOC_MEDIA_RE,
    _DAC_MEDIA_RE,
    _META_LINE_RE,
    _SW_EEPROM_ERR_RE,
    _SW_FEC_TOKEN_RE,
    _SW_MEDIA_RE,
    _SW_PART_RE,
    _SW_PRBS_ROW_RE,
    _SW_SAMPLE_HDR_RE,
    _SW_SEP_LINE_RE,
    _SW_SERIAL_RE,
    _SW_SFP_PASS_RE,
    _SW_TEMP_RE,
    _SYNC_LOST_STATES,
    MAX_INPUT_BYTES,
    TelemetryParseError,
    _clean_module_serial,
    _normalize_console_capture,
    _parse_ber,
    _parse_finite_float,
    parse_telemetry_text,
)

_TR_FPP_HDR_RE = re.compile(
    r"^\s*(fpp(\d+))\(\s*\d+\s*\)\s+(\S+)\s+(\d+)\s+(\S+)(.*)$",
    re.I,
)
_TR_FPP_BER_RE = re.compile(r"^\s*(fpp(\d+))\[(\d+)\]\s*:\s*([^\s]+)\s*$", re.I)
_TR_PORT_HDR_RE = re.compile(r"^\s*Port\s+(\d+)\s*:(.*)$", re.I)
_TR_VENDOR_RE = re.compile(
    r"\bVendor(?:\s+Name)?\s*:\s*(.+?)"
    r"(?=\s{2,}|\s+(?:Vendor\s+(?:Part|Serial)|Part\s+(?:Number|Num)|"
    r"Serial(?:\s+(?:Number|Num))?|Medium\s+Type|Media\s+Type|Cable\s+Type|"
    r"Temp(?:erature)?|Port)\s*:|$)",
    re.I,
)
_TR_EEPROM_DETAIL_RE = re.compile(
    r"^\s*(?:Vendor(?:\s+(?:Name|Part\s+(?:Number|Num)|Serial(?:\s+(?:Number|Num))?))?"
    r"|(?:Module\s+)?Serial(?:\s+(?:Number|Num))?"
    r"|Part\s+(?:Number|Num)"
    r"|(?:Medium|Media|Cable)\s+Type"
    r"|Temp(?:erature)?(?:\s*\[C\]|\s*\(C\))?"
    r"|Failed\s+to\s+read\b"
    r"|eeprom\s+read\s+failed\b"
    r"|i2c\s+read\s+failed\b"
    r"|Identifier|Connector|Wavelength|Length|Present|Status)\b",
    re.I,
)


class TranscriptError(ValueError):
    """Raised when a switch transcript cannot be read or queried."""


@dataclass(frozen=True, slots=True)
class PortInventoryEntry:
    """Parsed per-port inventory, EEPROM metadata, and BER summary from a switch transcript."""

    port_num: int
    port_name: str
    unit_id: str | None = None
    link_state: str = "UP"
    speed: str | None = None
    fec_type: str | None = None
    media_type: str = "OPTICAL"
    vendor: str | None = None
    part_number: str | None = None
    module_serial: str | None = None
    temperature_c: float | None = None
    eeprom_read_error: str | None = None
    eeprom_readable: bool = False
    status_line: str | None = None
    eeprom_lines: tuple[str, ...] = ()
    ber_sample_count: int = 0
    peak_ber: float | None = None
    peak_sample_index: int | None = None
    latest_ber: float | None = None
    sync_lost_lanes: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SwitchTranscript:
    """Parsed multi-port switch console transcript."""

    unit_id: str | None
    ports: Mapping[int, PortInventoryEntry]
    sfp_pass_count: int
    total_ber_samples: int
    port_ber_blocks: Mapping[int, tuple[tuple[str | None, tuple[str, ...]], ...]]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExtractedPortResult:
    """Single-port extraction and triage verdict from a switch transcript."""

    unit_id: str | None
    port_num: int
    port_name: str
    inventory: PortInventoryEntry
    telemetry: PortTelemetry | None
    verdict: PortVerdict
    neighbor_eeprom: tuple[PortInventoryEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class UnreadableEepromFallback:
    """Failing or marginal port with unreadable EEPROM surfaced when --serial lookup misses."""

    unit_id: str | None
    port_num: int
    port_name: str
    status: str
    action: str
    peak_ber: float | None
    peak_sample_index: int | None
    ber_sample_count: int
    latest_ber: float | None
    eeprom_read_error: str | None
    module_serial: str | None
    verdict: PortVerdict
    neighbor_eeprom: tuple[PortInventoryEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class TranscriptReport:
    """Top-level extraction and triage report for a multi-port switch console transcript."""

    source_path: str
    unit_id: str | None
    profile_sha256: str
    schema_version: int
    mode: str
    query_port: int | None
    query_serial: str | None
    total_ports_parsed: int
    sfp_pass_count: int
    results: tuple[ExtractedPortResult, ...]
    unreadable_fallbacks: tuple[UnreadableEepromFallback, ...]
    exit_code: int
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _clean_text_field(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = _clean_module_serial(raw)
    return cleaned


def _parse_eeprom_lines(
    lines: list[str],
    port_num: int,
) -> tuple[str | None, str | None, str | None, str | None, float | None, str | None]:
    vendor: str | None = None
    part_num: str | None = None
    serial: str | None = None
    media_type: str | None = None
    temp_c: float | None = None
    eeprom_err: str | None = None

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        m_err = _SW_EEPROM_ERR_RE.search(stripped)
        if m_err:
            ret_num = next(g for g in m_err.groups() if g is not None)
            eeprom_err = f"ret={ret_num}"
            continue

        m_ven = _TR_VENDOR_RE.search(stripped)
        if m_ven:
            vendor = _clean_text_field(m_ven.group(1))

        m_part = _SW_PART_RE.search(stripped)
        if m_part:
            part_num = _clean_text_field(m_part.group(1))
            if part_num is not None and media_type is None:
                if _DAC_MEDIA_RE.search(part_num):
                    media_type = "DAC"
                elif _AOC_MEDIA_RE.search(part_num):
                    media_type = "AOC"

        m_sn = _SW_SERIAL_RE.search(stripped)
        if m_sn:
            serial = _clean_module_serial(m_sn.group(1))

        m_med = _SW_MEDIA_RE.search(stripped)
        if m_med:
            med_val = m_med.group(1)
            if _DAC_MEDIA_RE.search(med_val):
                media_type = "DAC"
            elif _AOC_MEDIA_RE.search(med_val):
                media_type = "AOC"
            elif _clean_text_field(med_val) is not None:
                media_type = "OPTICAL"

        m_temp = _SW_TEMP_RE.search(stripped)
        if m_temp:
            with contextlib.suppress(TelemetryParseError):
                temp_c = _parse_finite_float(m_temp.group(1), "temperature_c", f"port-{port_num}")

    return (vendor, part_num, serial, media_type, temp_c, eeprom_err)


def parse_switch_transcript(text: str, unit_id: str | None = None) -> SwitchTranscript:
    """Parse a raw multi-port switch console transcript into structured per-port data."""
    if not text.strip():
        raise TranscriptError("switch transcript is empty")

    normalized = _normalize_console_capture(text)
    raw_lines = normalized.splitlines()

    meta: dict[str, str] = {}
    body_lines: list[str] = []
    for line in raw_lines:
        m_meta = _META_LINE_RE.match(line)
        if m_meta:
            meta[m_meta.group(1).strip().lower()] = m_meta.group(2).strip()
        else:
            body_lines.append(line)

    resolved_unit = unit_id or meta.get("unit_id") or meta.get("unit") or None

    port_status: dict[int, tuple[str, str, str, str | None, str | None, str | None]] = {}
    # port_num -> (port_name, status_line, link_state, speed, fec_type, media_type)

    sfp_passes: list[dict[int, list[str]]] = []
    standalone_eeprom: dict[int, list[str]] = {}
    current_eeprom_port: int | None = None

    # port_num -> list of (sample_header, raw_lines, lane_ber_dict, sync_lost_set)
    port_samples: dict[
        int, list[tuple[str | None, list[str], dict[int, float | None], set[int]]]
    ] = {}
    port_last_epoch: dict[int, int] = {}
    port_last_sep: dict[int, int] = {}
    port_is_fpp: set[int] = set()

    sample_epoch = 0
    saw_sep_epoch = 0
    current_sample_header: str | None = None

    def _record_port_ber_line(
        port_num: int,
        raw_lane: int,
        ber_val: float | None,
        is_sync_lost: bool,
        raw_line: str,
    ) -> None:
        samples_for_port = port_samples.setdefault(port_num, [])
        need_new_sample = False
        if not samples_for_port or port_last_epoch.get(port_num) != sample_epoch:
            need_new_sample = True
        else:
            last_lanes = samples_for_port[-1][2]
            if (
                raw_lane in last_lanes
                and port_last_sep.get(port_num) != saw_sep_epoch
                and raw_lane == min(last_lanes)
            ):
                need_new_sample = True

        if need_new_sample:
            hdr = current_sample_header
            samples_for_port.append((hdr, [], {}, set()))

        _hdr, lines_buf, lane_map, sync_set = samples_for_port[-1]
        lines_buf.append(raw_line)
        lane_map[raw_lane] = ber_val
        if is_sync_lost:
            sync_set.add(raw_lane)
        port_last_epoch[port_num] = sample_epoch
        port_last_sep[port_num] = saw_sep_epoch

    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            current_eeprom_port = None
            continue

        if _SW_SFP_PASS_RE.match(stripped):
            sfp_passes.append({})
            current_eeprom_port = None
            continue

        if _SW_SAMPLE_HDR_RE.match(stripped):
            sample_epoch += 1
            current_sample_header = stripped
            current_eeprom_port = None
            continue

        if _SW_SEP_LINE_RE.match(stripped):
            saw_sep_epoch += 1
            current_eeprom_port = None
            continue

        m_fpp_hdr = _TR_FPP_HDR_RE.match(stripped)
        if m_fpp_hdr:
            current_eeprom_port = None
            pname = m_fpp_hdr.group(1)
            pnum = int(m_fpp_hdr.group(2))
            port_is_fpp.add(pnum)
            state_tok = m_fpp_hdr.group(3).upper()
            lstate = "UP" if state_tok in ("UP", "ACTIVE", "LINKUP") else state_tok
            spd = m_fpp_hdr.group(5)
            tail = m_fpp_hdr.group(6)
            m_fec = _SW_FEC_TOKEN_RE.search(tail)
            fec_tok = m_fec.group(1) if m_fec else None
            mtype: str | None = None
            if _DAC_MEDIA_RE.search(tail):
                mtype = "DAC"
            elif _AOC_MEDIA_RE.search(tail):
                mtype = "AOC"
            port_status[pnum] = (pname, stripped, lstate, spd, fec_tok, mtype)
            continue

        m_fpp_ber = _TR_FPP_BER_RE.match(stripped)
        if m_fpp_ber:
            current_eeprom_port = None
            pnum = int(m_fpp_ber.group(2))
            port_is_fpp.add(pnum)
            raw_lane = int(m_fpp_ber.group(3))
            val_tok = m_fpp_ber.group(4)
            if val_tok.upper() in _SYNC_LOST_STATES:
                _record_port_ber_line(pnum, raw_lane, None, True, stripped)
            else:
                try:
                    ber_v: float | None = _parse_ber(
                        val_tok, f"port_{pnum}_lane_{raw_lane}.pre_fec_ber", f"fpp{pnum}"
                    )
                except TelemetryParseError:
                    ber_v = None
                _record_port_ber_line(pnum, raw_lane, ber_v, False, stripped)
            continue

        m_prbs = _SW_PRBS_ROW_RE.match(stripped)
        if m_prbs:
            current_eeprom_port = None
            parts = [p.strip() for p in m_prbs.group(1).split(":")]
            if len(parts) >= 8 and parts[0].isdigit() and parts[1].isdigit():
                pnum = int(parts[0])
                raw_lane = int(parts[1])
                sync_status = parts[6].upper()
                ber_tok = parts[7]
                if sync_status in _SYNC_LOST_STATES:
                    _record_port_ber_line(pnum, raw_lane, None, True, stripped)
                else:
                    try:
                        ber_v = _parse_ber(
                            ber_tok, f"port_{pnum}_lane_{raw_lane}.pre_fec_ber", f"Port {pnum}"
                        )
                    except TelemetryParseError:
                        ber_v = None
                    _record_port_ber_line(pnum, raw_lane, ber_v, False, stripped)
            continue

        m_port_hdr = _TR_PORT_HDR_RE.match(stripped)
        if m_port_hdr:
            pnum = int(m_port_hdr.group(1))
            current_eeprom_port = pnum
            target_eeprom = sfp_passes[-1] if sfp_passes else standalone_eeprom
            target_eeprom.setdefault(pnum, []).append(stripped)
            continue

        if current_eeprom_port is not None and _TR_EEPROM_DETAIL_RE.match(stripped):
            target_eeprom = sfp_passes[-1] if sfp_passes else standalone_eeprom
            target_eeprom.setdefault(current_eeprom_port, []).append(stripped)
            continue

        current_eeprom_port = None

    final_eeprom = sfp_passes[-1] if sfp_passes else standalone_eeprom
    warnings: list[str] = []
    if len(sfp_passes) > 1:
        warnings.append("multiple_sfp_passes_used_last")

    all_port_nums = sorted(set(port_status) | set(final_eeprom) | set(port_samples))
    if not all_port_nums:
        raise TranscriptError("no switch ports, EEPROM entries, or BER samples found in transcript")

    ports_out: dict[int, PortInventoryEntry] = {}
    ber_blocks_out: dict[int, tuple[tuple[str | None, tuple[str, ...]], ...]] = {}

    for pnum in all_port_nums:
        status_rec = port_status.get(pnum)
        eeprom_lines = final_eeprom.get(pnum, [])
        samples = port_samples.get(pnum, [])

        vendor, part_num, serial, eeprom_media, temp_c, eeprom_err = _parse_eeprom_lines(
            eeprom_lines, pnum
        )
        if status_rec is not None:
            pname, status_line, lstate, spd, fec_tok, status_media = status_rec
        else:
            pname = f"fpp{pnum}" if pnum in port_is_fpp else f"Port {pnum}"
            status_line = None
            lstate = "UP"
            spd = None
            fec_tok = None
            status_media = None

        media_type = eeprom_media or status_media or "OPTICAL"
        if media_type == "DAC" or (temp_c is not None and temp_c <= 0.0):
            temp_c = None

        eeprom_readable = serial is not None and eeprom_err is None

        sample_worsts: list[float | None] = []
        raw_sync_all: set[int] = set()
        all_lanes_seen: set[int] = set()
        blocks_for_port: list[tuple[str | None, tuple[str, ...]]] = []
        for hdr, raw_ber_lines, lane_map, sync_set in samples:
            blocks_for_port.append((hdr, tuple(raw_ber_lines)))
            all_lanes_seen.update(lane_map.keys())
            raw_sync_all.update(sync_set)
            finite = [v for v in lane_map.values() if v is not None]
            sample_worsts.append(max(finite) if finite else None)

        if blocks_for_port:
            ber_blocks_out[pnum] = tuple(blocks_for_port)

        peak_ber: float | None = None
        peak_sample_idx: int | None = None
        for idx_1, sw in enumerate(sample_worsts, start=1):
            if sw is not None and (peak_ber is None or sw > peak_ber):
                peak_ber = sw
                peak_sample_idx = idx_1
        latest_ber = sample_worsts[-1] if sample_worsts else None

        if raw_sync_all:
            zero_based = bool(all_lanes_seen) and min(all_lanes_seen) == 0
            sync_lost_lanes = tuple(
                (ln + 1 if zero_based else ln) for ln in sorted(raw_sync_all)
            )
        else:
            sync_lost_lanes = ()

        ports_out[pnum] = PortInventoryEntry(
            port_num=pnum,
            port_name=pname,
            unit_id=resolved_unit,
            link_state=lstate,
            speed=spd,
            fec_type=fec_tok,
            media_type=media_type,
            vendor=vendor,
            part_number=part_num,
            module_serial=serial,
            temperature_c=temp_c,
            eeprom_read_error=eeprom_err,
            eeprom_readable=eeprom_readable,
            status_line=status_line,
            eeprom_lines=tuple(eeprom_lines),
            ber_sample_count=len(samples),
            peak_ber=peak_ber,
            peak_sample_index=peak_sample_idx,
            latest_ber=latest_ber,
            sync_lost_lanes=sync_lost_lanes,
        )

    total_samples = max((len(v) for v in ber_blocks_out.values()), default=0)
    return SwitchTranscript(
        unit_id=resolved_unit,
        ports=ports_out,
        sfp_pass_count=len(sfp_passes),
        total_ber_samples=total_samples,
        port_ber_blocks=ber_blocks_out,
        warnings=tuple(warnings),
    )


def _neighbor_entries(
    transcript: SwitchTranscript, port_num: int
) -> tuple[PortInventoryEntry, ...]:
    return tuple(
        transcript.ports[n]
        for n in (port_num - 1, port_num, port_num + 1)
        if n in transcript.ports
    )


def extract_port_telemetry(
    transcript: SwitchTranscript,
    port_num: int,
    bundle: ProfileBundle,
    *,
    neighbor_context: bool = False,
) -> ExtractedPortResult:
    """Extract and evaluate telemetry for a single port from a parsed switch transcript."""
    entry = transcript.ports.get(port_num)
    if entry is None:
        raise TranscriptError(f"port {port_num} not found in switch transcript")

    link_id = f"{transcript.unit_id}:{entry.port_name}" if transcript.unit_id else entry.port_name
    synth_lines: list[str] = []
    if entry.status_line:
        synth_lines.append(entry.status_line)
    if entry.eeprom_lines:
        synth_lines.extend(entry.eeprom_lines)

    ber_blocks = transcript.port_ber_blocks.get(port_num, ())
    for s_idx, (hdr, lines) in enumerate(ber_blocks, start=1):
        synth_lines.append(hdr if hdr else f"=== Sample {s_idx} ===")
        synth_lines.extend(lines)

    synth_text = "\n".join(synth_lines)
    telemetry: PortTelemetry | None
    try:
        tel = parse_telemetry_text(
            synth_text,
            bundle,
            link_id=link_id,
            parser_format="switch_ber",
        )
        if (
            transcript.sfp_pass_count > 1
            and "multiple_sfp_passes_used_last" not in tel.parse_warnings
        ):
            tel = replace(
                tel,
                parse_warnings=(*tel.parse_warnings, "multiple_sfp_passes_used_last"),
            )
        telemetry = tel
        verdict = evaluate_telemetry(tel, bundle)
    except TelemetryParseError as exc:
        telemetry = None
        verdict = incomplete_telemetry_verdict(link_id, bundle, exc.reason_code, str(exc))

    neighbors = _neighbor_entries(transcript, port_num) if neighbor_context else ()
    return ExtractedPortResult(
        unit_id=transcript.unit_id,
        port_num=port_num,
        port_name=entry.port_name,
        inventory=entry,
        telemetry=telemetry,
        verdict=verdict,
        neighbor_eeprom=neighbors,
    )


def _port_is_evaluable_for_scan(transcript: SwitchTranscript, entry: PortInventoryEntry) -> bool:
    return (
        entry.port_num in transcript.port_ber_blocks
        or entry.link_state.upper() in _DOWN_STATES
        or entry.eeprom_read_error is not None
    )


def _read_transcript_file(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            raw_bytes = fh.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise TranscriptError(f"cannot read transcript {path}: {exc}") from exc
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise TranscriptError(
            f"transcript {path.name} exceeds {MAX_INPUT_BYTES} byte limit"
        )
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TranscriptError(f"transcript {path.name} is not valid UTF-8: {exc}") from exc


def triage_switch_transcript(
    path: Path,
    bundle: ProfileBundle,
    *,
    unit_id: str | None = None,
    port: int | None = None,
    serial: str | None = None,
    neighbor_context: bool = False,
    all_failing: bool = False,
) -> TranscriptReport:
    """Parse a multi-port switch transcript file and triage target or failing ports."""
    raw_text = _read_transcript_file(path)
    transcript = parse_switch_transcript(raw_text, unit_id=unit_id)

    if port is not None:
        res = extract_port_telemetry(
            transcript, port, bundle, neighbor_context=neighbor_context
        )
        return TranscriptReport(
            source_path=str(path),
            unit_id=transcript.unit_id,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            mode="port",
            query_port=port,
            query_serial=None,
            total_ports_parsed=len(transcript.ports),
            sfp_pass_count=transcript.sfp_pass_count,
            results=(res,),
            unreadable_fallbacks=(),
            exit_code=res.verdict.exit_code,
            warnings=transcript.warnings,
        )

    if serial is not None:
        query_sn = serial.strip()
        if not query_sn:
            raise TranscriptError("--serial must be a non-empty string")
        matched_ports = [
            pnum
            for pnum, entry in sorted(transcript.ports.items())
            if entry.module_serial is not None
            and entry.module_serial.casefold() == query_sn.casefold()
        ]
        if matched_ports:
            results = tuple(
                extract_port_telemetry(
                    transcript, pnum, bundle, neighbor_context=neighbor_context
                )
                for pnum in matched_ports
            )
            max_exit = max(r.verdict.exit_code for r in results)
            return TranscriptReport(
                source_path=str(path),
                unit_id=transcript.unit_id,
                profile_sha256=bundle.sha256,
                schema_version=bundle.schema_version,
                mode="serial",
                query_port=None,
                query_serial=query_sn,
                total_ports_parsed=len(transcript.ports),
                sfp_pass_count=transcript.sfp_pass_count,
                results=results,
                unreadable_fallbacks=(),
                exit_code=max_exit,
                warnings=transcript.warnings,
            )

        # Degraded-EEPROM fallback: NEVER attach the searched serial to unreadable ports.
        fallbacks: list[UnreadableEepromFallback] = []
        for pnum, entry in sorted(transcript.ports.items()):
            if not _port_is_evaluable_for_scan(transcript, entry):
                continue
            if entry.eeprom_readable:
                continue
            res = extract_port_telemetry(
                transcript, pnum, bundle, neighbor_context=neighbor_context
            )
            if res.verdict.exit_code == EXIT_PASS:
                continue
            tel = res.telemetry
            fallbacks.append(
                UnreadableEepromFallback(
                    unit_id=transcript.unit_id,
                    port_num=pnum,
                    port_name=entry.port_name,
                    status=res.verdict.status,
                    action=res.verdict.action,
                    peak_ber=tel.fec.raw_pre_fec_ber if tel is not None else entry.peak_ber,
                    peak_sample_index=(
                        tel.fec.peak_sample_index if tel is not None else entry.peak_sample_index
                    ),
                    ber_sample_count=(
                        tel.fec.ber_sample_count if tel is not None else entry.ber_sample_count
                    ),
                    latest_ber=(
                        tel.fec.latest_pre_fec_ber if tel is not None else entry.latest_ber
                    ),
                    eeprom_read_error=(
                        tel.eeprom_read_error if tel is not None else entry.eeprom_read_error
                    ),
                    module_serial=None,
                    verdict=res.verdict,
                    neighbor_eeprom=res.neighbor_eeprom,
                )
            )

        if fallbacks:
            note = (
                f"serial {query_sn!r} not found in transcript; listing {len(fallbacks)} "
                "failing/marginal port(s) with unreadable EEPROM "
                "(searched serial NOT attached — verify physical label)"
            )
        else:
            note = (
                f"serial {query_sn!r} not found in transcript; "
                "no failing/marginal ports with unreadable EEPROM detected"
            )

        return TranscriptReport(
            source_path=str(path),
            unit_id=transcript.unit_id,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            mode="serial_fallback",
            query_port=None,
            query_serial=query_sn,
            total_ports_parsed=len(transcript.ports),
            sfp_pass_count=transcript.sfp_pass_count,
            results=(),
            unreadable_fallbacks=tuple(fallbacks),
            exit_code=EXIT_ESCALATE,
            notes=(note,),
            warnings=transcript.warnings,
        )

    # Default / --all-failing mode: evaluate all ports with telemetry and keep failing/marginal.
    _ = all_failing
    failing_results: list[ExtractedPortResult] = []
    for pnum, entry in sorted(transcript.ports.items()):
        if not _port_is_evaluable_for_scan(transcript, entry):
            continue
        res = extract_port_telemetry(
            transcript, pnum, bundle, neighbor_context=neighbor_context
        )
        if res.verdict.exit_code != EXIT_PASS:
            failing_results.append(res)

    failing_results.sort(key=lambda r: (-r.verdict.priority_score, r.port_num))
    max_exit = max((r.verdict.exit_code for r in failing_results), default=EXIT_PASS)
    notes: tuple[str, ...] = ()
    if not failing_results:
        notes = ("all evaluated ports in transcript passed thresholds",)

    return TranscriptReport(
        source_path=str(path),
        unit_id=transcript.unit_id,
        profile_sha256=bundle.sha256,
        schema_version=bundle.schema_version,
        mode="all_failing",
        query_port=None,
        query_serial=None,
        total_ports_parsed=len(transcript.ports),
        sfp_pass_count=transcript.sfp_pass_count,
        results=tuple(failing_results),
        unreadable_fallbacks=(),
        exit_code=max_exit,
        notes=notes,
        warnings=transcript.warnings,
    )
