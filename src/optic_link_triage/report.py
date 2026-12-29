"""Deterministic table, JSON, and CSV formatters for verdicts and rack queues."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from .isolation import IsolationVerdict
from .models import PortVerdict, RackQueueReport
from .transcript import PortInventoryEntry, TranscriptReport


def verdict_to_dict(verdict: PortVerdict) -> dict[str, Any]:
    """Convert a PortVerdict into a JSON-safe dictionary."""
    physics_dict: dict[str, Any] | None = None
    if verdict.physics is not None:
        p = verdict.physics
        physics_dict = {
            "banks": [
                {
                    "bank_index": b.bank_index,
                    "below_lw_lanes": list(b.below_lw_lanes),
                    "lanes": list(b.lanes),
                    "los_lanes": list(b.los_lanes),
                    "max_rx_dbm": b.max_rx_dbm,
                    "median_bias_ma": b.median_bias_ma,
                    "median_rx_dbm": b.median_rx_dbm,
                    "median_tx_dbm": b.median_tx_dbm,
                    "min_rx_dbm": b.min_rx_dbm,
                    "rx_skew_db": b.rx_skew_db,
                    "rx_spread_db": b.rx_spread_db,
                }
                for b in p.banks
            ],
            "cliff_ber": p.cliff_ber,
            "env_source": p.env_source,
            "fec_cliff_ratio": (
                round(p.fec_cliff_ratio, 6) if p.fec_cliff_ratio is not None else None
            ),
            "fec_headroom_decades": (
                round(p.fec_headroom_decades, 4) if p.fec_headroom_decades is not None else None
            ),
            "optical_source": p.optical_source,
            "overdrive_lanes": list(p.overdrive_lanes),
            "rs544_cw_fail_prob": p.rs544_cw_fail_prob,
        }

    return {
        "action": verdict.action,
        "annotations": dict(verdict.annotations),
        "confidence": verdict.confidence,
        "errors": list(verdict.errors),
        "evidence": list(verdict.evidence),
        "exit_code": verdict.exit_code,
        "fault_group": verdict.fault_group,
        "is_link_down": verdict.is_link_down,
        "link_id": verdict.link_id,
        "matches": [
            {
                "action": m.action,
                "annotations": dict(m.annotations),
                "confidence": m.confidence,
                "detector": m.detector,
                "evidence": list(m.evidence),
                "fault_group": m.fault_group,
                "severity": m.severity,
            }
            for m in verdict.matches
        ],
        "parse_warnings": list(verdict.parse_warnings),
        "parser_format": verdict.parser_format,
        "physics": physics_dict,
        "priority_score": verdict.priority_score,
        "profile_name": verdict.profile_name,
        "profile_sha256": verdict.profile_sha256,
        "schema_version": verdict.schema_version,
        "status": verdict.status,
        "uncorrectable_delta": verdict.uncorrectable_delta,
    }


def queue_to_dict(report: RackQueueReport) -> dict[str, Any]:
    """Convert a RackQueueReport into a JSON-safe dictionary."""
    return {
        "action_count": report.action_count,
        "escalate_count": report.escalate_count,
        "healthy_count": report.healthy_count,
        "max_exit_code": report.max_exit_code,
        "profile_sha256": report.profile_sha256,
        "schema_version": report.schema_version,
        "total_ports": report.total_ports,
        "verdicts": [verdict_to_dict(v) for v in report.verdicts],
    }


def format_verdict(verdict: PortVerdict, fmt: str) -> str:
    """Format a single PortVerdict as table, json, or csv."""
    if fmt == "json":
        return json.dumps(verdict_to_dict(verdict), indent=2, sort_keys=True, allow_nan=False)
    if fmt == "csv":
        return _format_csv([verdict])
    lines = [
        f"link_id       : {verdict.link_id}",
        f"status        : {verdict.status} (exit {verdict.exit_code})",
        f"priority_score: {verdict.priority_score:.2f}",
        f"profile       : {verdict.profile_name or '-'} (parser={verdict.parser_format or '-'})",
        f"profiles_sha  : {verdict.profile_sha256[:12]} (schema v{verdict.schema_version})",
        f"fault_group   : {verdict.fault_group}",
        f"action        : {verdict.action}",
        f"confidence    : {verdict.confidence:.2f}",
    ]
    if verdict.annotations:
        ann = ", ".join(f"{k}={v}" for k, v in verdict.annotations)
        lines.append(f"annotations   : {ann}")
    if verdict.physics is not None:
        if verdict.physics.fec_headroom_decades is not None:
            lines.append(
                f"kp4_headroom  : {verdict.physics.fec_headroom_decades:+.3f} decades "
                f"({verdict.physics.fec_cliff_ratio:.2f}x to "
                f"{verdict.physics.cliff_ber:.1e} cliff)"
            )
        for bank in verdict.physics.banks:
            skew_str = f"{bank.rx_skew_db:.2f} dB" if bank.rx_skew_db is not None else "all-LOS"
            lines.append(
                f"bank[{bank.bank_index}]       : lanes {bank.lanes[0]}-{bank.lanes[-1]}, "
                f"rx {bank.min_rx_dbm:.2f}..{bank.max_rx_dbm:.2f} dBm, skew {skew_str}"
            )
    if verdict.parse_warnings:
        lines.append(f"warnings      : {', '.join(verdict.parse_warnings)}")
    if verdict.evidence:
        lines.append("evidence      :")
        for ev in verdict.evidence:
            lines.append(f"  - {ev}")
    return "\n".join(lines)


def format_queue(report: RackQueueReport, fmt: str) -> str:
    """Format a RackQueueReport as table, json, or csv."""
    if fmt == "json":
        return json.dumps(queue_to_dict(report), indent=2, sort_keys=True, allow_nan=False)
    if fmt == "csv":
        return _format_csv(list(report.verdicts))

    header = (
        f"optic-link-triage rack queue "
        f"(ports={report.total_ports} healthy={report.healthy_count} "
        f"action={report.action_count} escalate={report.escalate_count} "
        f"profiles={report.profile_sha256[:12]})"
    )
    cols = (
        f"{'RANK':>4}  {'SCORE':>6}  {'STATUS':<14}  {'PORT':<32}  "
        f"{'PROFILE':<10}  {'ACTION':<38}  {'CONF':>4}  {'EXIT':>4}"
    )
    sep = "-" * len(cols)
    rows = [header, sep, cols, sep]
    for rank, v in enumerate(report.verdicts, start=1):
        rows.append(
            f"{rank:>4}  {v.priority_score:>6.2f}  {v.status:<14}  {v.link_id:<32}  "
            f"{(v.profile_name or '-'):<10}  {v.action:<38}  {v.confidence:>4.2f}  {v.exit_code:>4}"
        )
    rows.append(sep)
    warn_rows = [v for v in report.verdicts if v.parse_warnings]
    for v in warn_rows:
        rows.append(f"warning: {v.link_id}: {', '.join(v.parse_warnings)}")
    rows.append(f"max_exit_code={report.max_exit_code}")
    return "\n".join(rows)


def _format_csv(verdicts: list[PortVerdict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "rank",
            "link_id",
            "profile",
            "parser",
            "status",
            "fault_group",
            "action",
            "confidence",
            "priority_score",
            "is_link_down",
            "uncorrectable_delta",
            "exit_code",
            "profile_sha256",
            "parse_warnings",
            "evidence",
        ]
    )
    for rank, v in enumerate(verdicts, start=1):
        writer.writerow(
            [
                rank,
                v.link_id,
                v.profile_name or "",
                v.parser_format or "",
                v.status,
                v.fault_group,
                v.action,
                f"{v.confidence:.2f}",
                f"{v.priority_score:.2f}",
                str(v.is_link_down).lower(),
                v.uncorrectable_delta,
                v.exit_code,
                v.profile_sha256,
                "; ".join(v.parse_warnings),
                "; ".join(v.evidence),
            ]
        )
    return buf.getvalue().rstrip("\n")


def isolation_verdict_to_dict(verdict: IsolationVerdict) -> dict[str, Any]:
    """Convert an IsolationVerdict into a JSON-safe dictionary."""
    return {
        "case_id": verdict.case_id,
        "control_module_sn": verdict.control_module_sn,
        "exit_code": verdict.exit_code,
        "media_type": verdict.media_type,
        "next_physical_step": verdict.next_physical_step,
        "port_a": verdict.port_a,
        "port_b": verdict.port_b,
        "profile_sha256": verdict.profile_sha256,
        "reasons": list(verdict.reasons),
        "rma_recommended": verdict.rma_recommended,
        "schema_version": verdict.schema_version,
        "stages": [
            {
                "capture_path": st.capture_path,
                "cleaned": st.cleaned,
                "load_state": st.load_state,
                "module_sn": st.module_sn,
                "outcome": st.outcome,
                "port": st.port,
                "reseated": st.reseated,
                "stage": st.stage,
                "verdict_action": st.verdict_action,
            }
            for st in verdict.stages
        ],
        "suspect_module_sn": verdict.suspect_module_sn,
        "verdict": verdict.verdict,
    }


def format_isolation_verdict(verdict: IsolationVerdict, fmt: str) -> str:
    """Format an IsolationVerdict as table or json."""
    if fmt == "json":
        return json.dumps(
            isolation_verdict_to_dict(verdict), indent=2, sort_keys=True, allow_nan=False
        )
    lines = [
        f"case_id           : {verdict.case_id}",
        f"verdict           : {verdict.verdict} (exit {verdict.exit_code})",
        f"rma_recommended   : {str(verdict.rma_recommended).lower()}",
        f"media_type        : {verdict.media_type}",
        f"suspect_module    : {verdict.suspect_module_sn or '-'} (port_a={verdict.port_a or '-'})",
        f"control_module    : {verdict.control_module_sn or '-'} (port_b={verdict.port_b or '-'})",
        f"profiles_sha      : {verdict.profile_sha256[:12]} (schema v{verdict.schema_version})",
        f"next_physical_step: {verdict.next_physical_step}",
    ]
    if verdict.stages:
        lines.append("stages            :")
        for st in verdict.stages:
            flags: list[str] = []
            if st.cleaned:
                flags.append("cleaned")
            if st.reseated:
                flags.append("reseated")
            flag_txt = f" [{','.join(flags)}]" if flags else ""
            lines.append(
                f"  - {st.stage:<7} {st.outcome:<8} sn={st.module_sn} "
                f"port={st.port} load={st.load_state}{flag_txt}"
            )
    if verdict.reasons:
        lines.append("reasons           :")
        for reason in verdict.reasons:
            lines.append(f"  - {reason}")
    return "\n".join(lines)


def _inventory_to_dict(entry: PortInventoryEntry) -> dict[str, Any]:
    return {
        "ber_sample_count": entry.ber_sample_count,
        "eeprom_read_error": entry.eeprom_read_error,
        "eeprom_readable": entry.eeprom_readable,
        "fec_type": entry.fec_type,
        "latest_ber": entry.latest_ber,
        "link_state": entry.link_state,
        "media_type": entry.media_type,
        "module_serial": entry.module_serial,
        "part_number": entry.part_number,
        "peak_ber": entry.peak_ber,
        "peak_sample_index": entry.peak_sample_index,
        "port_name": entry.port_name,
        "port_num": entry.port_num,
        "speed": entry.speed,
        "sync_lost_lanes": list(entry.sync_lost_lanes),
        "temperature_c": entry.temperature_c,
        "unit_id": entry.unit_id,
        "vendor": entry.vendor,
    }


def transcript_report_to_dict(report: TranscriptReport) -> dict[str, Any]:
    """Convert a TranscriptReport into a JSON-safe dictionary."""
    return {
        "exit_code": report.exit_code,
        "mode": report.mode,
        "notes": list(report.notes),
        "profile_sha256": report.profile_sha256,
        "query_port": report.query_port,
        "query_serial": report.query_serial,
        "results": [
            {
                "inventory": _inventory_to_dict(r.inventory),
                "neighbor_eeprom": [_inventory_to_dict(n) for n in r.neighbor_eeprom],
                "port_name": r.port_name,
                "port_num": r.port_num,
                "unit_id": r.unit_id,
                "verdict": verdict_to_dict(r.verdict),
            }
            for r in report.results
        ],
        "schema_version": report.schema_version,
        "sfp_pass_count": report.sfp_pass_count,
        "source_path": report.source_path,
        "total_ports_parsed": report.total_ports_parsed,
        "unreadable_fallbacks": [
            {
                "action": fb.action,
                "ber_sample_count": fb.ber_sample_count,
                "eeprom_read_error": fb.eeprom_read_error,
                "latest_ber": fb.latest_ber,
                "module_serial": fb.module_serial,
                "neighbor_eeprom": [_inventory_to_dict(n) for n in fb.neighbor_eeprom],
                "peak_ber": fb.peak_ber,
                "peak_sample_index": fb.peak_sample_index,
                "port_name": fb.port_name,
                "port_num": fb.port_num,
                "status": fb.status,
                "unit_id": fb.unit_id,
                "verdict": verdict_to_dict(fb.verdict),
            }
            for fb in report.unreadable_fallbacks
        ],
        "unit_id": report.unit_id,
        "warnings": list(report.warnings),
    }


def _fmt_ber(val: float | None) -> str:
    return f"{val:.2e}" if val is not None else "-"


def _fmt_sample(peak_idx: int | None, count: int) -> str:
    if count <= 0:
        return "-"
    if peak_idx is None:
        return f"-/{count}"
    return f"{peak_idx}/{count}"


def _append_neighbor_context(
    lines: list[str], target_port: int, neighbors: tuple[PortInventoryEntry, ...]
) -> None:
    if not neighbors:
        return
    lines.append(f"neighbor_eeprom (around port {target_port}):")
    for nb in neighbors:
        marker = "*" if nb.port_num == target_port else " "
        sn = nb.module_serial or "-"
        part = nb.part_number or "-"
        err = f" eeprom_err={nb.eeprom_read_error}" if nb.eeprom_read_error else ""
        lines.append(
            f"  {marker} Port {nb.port_num:<3} ({nb.port_name:<6}) "
            f"sn={sn:<20} part={part:<18} media={nb.media_type}{err}"
        )


def format_transcript_report(report: TranscriptReport, fmt: str) -> str:
    """Format a TranscriptReport as table or json."""
    if fmt == "json":
        return json.dumps(
            transcript_report_to_dict(report), indent=2, sort_keys=True, allow_nan=False
        )

    unit_lbl = report.unit_id or "-"
    header = (
        f"optic-link-triage transcript extract "
        f"(mode={report.mode} unit={unit_lbl} ports={report.total_ports_parsed} "
        f"sfp_passes={report.sfp_pass_count} profiles={report.profile_sha256[:12]})"
    )
    lines = [header]
    if report.warnings:
        lines.append(f"warnings: {', '.join(report.warnings)}")
    for note in report.notes:
        lines.append(f"note    : {note}")

    if report.results:
        if len(report.results) == 1:
            res = report.results[0]
            lines.append("-" * 96)
            lines.append(format_verdict(res.verdict, "table"))
            lines.append(
                f"module_serial : {res.inventory.module_serial or '-'} "
                f"(eeprom_err={res.inventory.eeprom_read_error or 'none'})"
            )
            _append_neighbor_context(lines, res.port_num, res.neighbor_eeprom)
            lines.append("-" * 96)
        else:
            cols = (
                f"{'UNIT':<6}  {'PORT':<7}  {'SERIAL':<20}  {'STATUS':<14}  "
                f"{'PEAK_BER':<10}  {'SAMPLE':<6}  {'EEPROM_ERR':<10}  {'ACTION':<38}  {'EXIT':>4}"
            )
            sep = "-" * len(cols)
            lines.extend([sep, cols, sep])
            for res in report.results:
                inv = res.inventory
                tel = res.telemetry
                peak = tel.fec.raw_pre_fec_ber if tel is not None else inv.peak_ber
                p_idx = tel.fec.peak_sample_index if tel is not None else inv.peak_sample_index
                s_cnt = tel.fec.ber_sample_count if tel is not None else inv.ber_sample_count
                lines.append(
                    f"{(res.unit_id or '-'):<6}  {res.port_name:<7}  "
                    f"{(inv.module_serial or '-'):<20}  {res.verdict.status:<14}  "
                    f"{_fmt_ber(peak):<10}  {_fmt_sample(p_idx, s_cnt):<6}  "
                    f"{(inv.eeprom_read_error or '-'):<10}  "
                    f"{res.verdict.action:<38}  {res.verdict.exit_code:>4}"
                )
            lines.append(sep)
            for res in report.results:
                _append_neighbor_context(lines, res.port_num, res.neighbor_eeprom)

    if report.unreadable_fallbacks:
        cols = (
            f"{'UNIT':<6}  {'PORT':<7}  {'STATUS':<14}  {'PEAK_BER':<10}  "
            f"{'SAMPLE':<6}  {'LATEST_BER':<10}  {'EEPROM_ERR':<10}  {'ACTION':<38}"
        )
        sep = "-" * len(cols)
        lines.extend([sep, cols, sep])
        for fb in report.unreadable_fallbacks:
            lines.append(
                f"{(fb.unit_id or '-'):<6}  {fb.port_name:<7}  {fb.status:<14}  "
                f"{_fmt_ber(fb.peak_ber):<10}  "
                f"{_fmt_sample(fb.peak_sample_index, fb.ber_sample_count):<6}  "
                f"{_fmt_ber(fb.latest_ber):<10}  {(fb.eeprom_read_error or '-'):<10}  "
                f"{fb.action:<38}"
            )
        lines.append(sep)
        for fb in report.unreadable_fallbacks:
            _append_neighbor_context(lines, fb.port_num, fb.neighbor_eeprom)

    lines.append(f"exit_code={report.exit_code}")
    return "\n".join(lines)
