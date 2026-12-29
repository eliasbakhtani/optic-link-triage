"""Deterministic table, JSON, and CSV formatters for verdicts and rack queues."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from .isolation import IsolationVerdict
from .models import PortVerdict, RackQueueReport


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
