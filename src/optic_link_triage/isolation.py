"""Physical A/B swap-isolation state machine for optical and copper RMA gating."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .engine import EXIT_ACTION, EXIT_ESCALATE, EXIT_PASS, analyze_file
from .models import ProfileBundle

_VALID_LOAD_STATES = frozenset({"cold_idle", "prbs_soak", "traffic_hot"})
_VALID_MEDIA_TYPES = frozenset({"OPTICAL", "DAC", "AOC"})
_STAGE_NAMES = ("t0", "t1", "control", "t2a", "t2b")


class IsolationCaseError(ValueError):
    """Raised when an isolation case JSON file cannot be read or decoded."""


@dataclass(frozen=True, slots=True)
class IsolationStageResult:
    """Normalized outcome of one physical isolation stage."""

    stage: str
    outcome: str
    module_sn: str
    port: str
    load_state: str
    cleaned: bool = False
    reseated: bool = False
    capture_path: str | None = None
    verdict_action: str | None = None


@dataclass(frozen=True, slots=True)
class IsolationVerdict:
    """Deterministic physical A/B swap-isolation verdict."""

    case_id: str
    profile_sha256: str
    schema_version: int
    media_type: str
    suspect_module_sn: str | None
    control_module_sn: str | None
    port_a: str | None
    port_b: str | None
    verdict: str
    rma_recommended: bool
    exit_code: int
    next_physical_step: str
    reasons: tuple[str, ...]
    stages: tuple[IsolationStageResult, ...]


def _parse_bool_flag(raw: dict[str, Any], key: str) -> bool:
    val = raw.get(key, False)
    return val is True


def _evaluate_stage(
    stage_name: str,
    raw_stage: Any,
    case_dir: Path,
    bundle: ProfileBundle,
) -> tuple[IsolationStageResult | None, str | None]:
    if not isinstance(raw_stage, dict):
        return None, f"stage {stage_name} must be a JSON object"

    module_sn = raw_stage.get("module_sn")
    port = raw_stage.get("port")
    load_state = raw_stage.get("load_state")

    if not isinstance(module_sn, str) or not module_sn.strip():
        return None, f"stage {stage_name} missing non-empty module_sn"
    if not isinstance(port, str) or not port.strip():
        return None, f"stage {stage_name} missing non-empty port"
    if not isinstance(load_state, str) or load_state.strip().lower() not in _VALID_LOAD_STATES:
        return (
            None,
            f"stage {stage_name} has invalid load_state {load_state!r} "
            f"(expected one of {sorted(_VALID_LOAD_STATES)})",
        )

    module_sn_clean = module_sn.strip()
    port_clean = port.strip()
    load_clean = load_state.strip().lower()
    cleaned = _parse_bool_flag(raw_stage, "cleaned")
    reseated = _parse_bool_flag(raw_stage, "reseated")

    capture_rel = raw_stage.get("capture")
    inline_status = raw_stage.get("status")

    if capture_rel is not None:
        if not isinstance(capture_rel, str) or not capture_rel.strip():
            return None, f"stage {stage_name} capture path must be a non-empty string"
        cap_path = Path(capture_rel)
        if not cap_path.is_absolute():
            cap_path = (case_dir / cap_path).resolve()
        if not cap_path.is_file():
            return None, f"stage {stage_name} capture file not found: {capture_rel}"
        parser_fmt = raw_stage.get("parser", "auto")
        profile_override = raw_stage.get("profile")
        verdict = analyze_file(
            cap_path,
            bundle,
            parser_format=str(parser_fmt),
            profile_name=str(profile_override) if profile_override is not None else None,
        )
        if verdict.exit_code == EXIT_PASS:
            outcome = "PASS"
        elif verdict.exit_code == EXIT_ACTION:
            outcome = "FAIL"
        else:
            outcome = "ESCALATE"
        return (
            IsolationStageResult(
                stage=stage_name,
                outcome=outcome,
                module_sn=module_sn_clean,
                port=port_clean,
                load_state=load_clean,
                cleaned=cleaned,
                reseated=reseated,
                capture_path=capture_rel,
                verdict_action=verdict.action,
            ),
            None,
        )

    if inline_status is not None:
        if not isinstance(inline_status, str):
            return None, f"stage {stage_name} status must be 'PASS' or 'FAIL'"
        norm_status = inline_status.strip().upper()
        if norm_status not in ("PASS", "FAIL"):
            return (
                None,
                f"stage {stage_name} status must be 'PASS' or 'FAIL', got {inline_status!r}",
            )
        return (
            IsolationStageResult(
                stage=stage_name,
                outcome=norm_status,
                module_sn=module_sn_clean,
                port=port_clean,
                load_state=load_clean,
                cleaned=cleaned,
                reseated=reseated,
            ),
            None,
        )

    return None, f"stage {stage_name} must specify either 'capture' or inline 'status'"


def _indeterminate(
    *,
    case_id: str,
    bundle: ProfileBundle,
    media_type: str,
    suspect_sn: str | None,
    control_sn: str | None,
    port_a: str | None,
    port_b: str | None,
    next_step: str,
    reasons: list[str],
    stages: list[IsolationStageResult],
) -> IsolationVerdict:
    return IsolationVerdict(
        case_id=case_id,
        profile_sha256=bundle.sha256,
        schema_version=bundle.schema_version,
        media_type=media_type,
        suspect_module_sn=suspect_sn,
        control_module_sn=control_sn,
        port_a=port_a,
        port_b=port_b,
        verdict="INDETERMINATE_NEEDS_PHYSICAL_STEP",
        rma_recommended=False,
        exit_code=EXIT_ESCALATE,
        next_physical_step=next_step,
        reasons=tuple(reasons),
        stages=tuple(stages),
    )


def evaluate_isolation_case(case_path: Path, bundle: ProfileBundle) -> IsolationVerdict:
    """Evaluate a physical A/B swap-isolation case JSON file with fail-closed RMA gating."""
    try:
        raw_text = case_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IsolationCaseError(f"cannot read isolation case {case_path}: {exc}") from exc

    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise IsolationCaseError(f"invalid isolation case JSON in {case_path}: {exc}") from exc

    if not isinstance(doc, dict):
        raise IsolationCaseError("isolation case JSON root must be an object")

    case_id = str(doc.get("case_id") or case_path.stem)
    media_raw = str(doc.get("media_type", "OPTICAL")).strip().upper()
    media_type = media_raw if media_raw in _VALID_MEDIA_TYPES else "OPTICAL"

    top_suspect_sn = (
        doc["suspect_module_sn"].strip()
        if isinstance(doc.get("suspect_module_sn"), str) and doc["suspect_module_sn"].strip()
        else None
    )
    top_control_sn = (
        doc["control_module_sn"].strip()
        if isinstance(doc.get("control_module_sn"), str) and doc["control_module_sn"].strip()
        else None
    )
    top_port_a = (
        doc["port_a"].strip()
        if isinstance(doc.get("port_a"), str) and doc["port_a"].strip()
        else None
    )
    top_port_b = (
        doc["port_b"].strip()
        if isinstance(doc.get("port_b"), str) and doc["port_b"].strip()
        else None
    )

    if isinstance(doc.get("stages"), dict):
        raw_stages: dict[str, Any] = doc["stages"]
    else:
        raw_stages = {k: doc[k] for k in _STAGE_NAMES if k in doc}

    evaluated: dict[str, IsolationStageResult] = {}
    ordered_stages: list[IsolationStageResult] = []
    case_dir = case_path.parent

    if media_raw not in _VALID_MEDIA_TYPES:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type="OPTICAL",
            suspect_sn=top_suspect_sn,
            control_sn=top_control_sn,
            port_a=top_port_a,
            port_b=top_port_b,
            next_step="Set media_type to OPTICAL, DAC, or AOC and re-evaluate",
            reasons=[f"invalid media_type {media_raw!r}"],
            stages=[],
        )

    for name in _STAGE_NAMES:
        if name not in raw_stages or raw_stages[name] is None:
            continue
        stage_res, err = _evaluate_stage(name, raw_stages[name], case_dir, bundle)
        if err is not None or stage_res is None:
            return _indeterminate(
                case_id=case_id,
                bundle=bundle,
                media_type=media_type,
                suspect_sn=top_suspect_sn,
                control_sn=top_control_sn,
                port_a=top_port_a,
                port_b=top_port_b,
                next_step=f"Fix or recapture stage {name} with valid telemetry and metadata",
                reasons=[err or f"stage {name} could not be evaluated"],
                stages=ordered_stages,
            )
        evaluated[name] = stage_res
        ordered_stages.append(stage_res)

    # Stage T0: initial failing baseline (suspect module X on port A).
    t0 = evaluated.get("t0")
    if t0 is None:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=top_suspect_sn,
            control_sn=top_control_sn,
            port_a=top_port_a,
            port_b=top_port_b,
            next_step="Capture initial failing baseline (t0) for suspect module X on port A",
            reasons=["missing t0 stage"],
            stages=ordered_stages,
        )

    suspect_sn = top_suspect_sn or t0.module_sn
    port_a = top_port_a or t0.port
    control_sn = top_control_sn or (
        evaluated["control"].module_sn if "control" in evaluated else None
    )
    port_b = top_port_b or (evaluated["control"].port if "control" in evaluated else None)

    if t0.module_sn != suspect_sn or t0.port != port_a:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t0 with suspect module {suspect_sn} installed in {port_a}",
            reasons=[
                f"t0 role mismatch: got module {t0.module_sn} on {t0.port}, "
                f"expected {suspect_sn} on {port_a}"
            ],
            stages=ordered_stages,
        )

    if t0.outcome == "ESCALATE":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Resolve escalated telemetry ({t0.verdict_action}) on {port_a} before RMA",
            reasons=[f"t0 capture escalated ({t0.verdict_action})"],
            stages=ordered_stages,
        )

    if t0.outcome == "PASS":
        if t0.load_state == "cold_idle":
            return _indeterminate(
                case_id=case_id,
                bundle=bundle,
                media_type=media_type,
                suspect_sn=suspect_sn,
                control_sn=control_sn,
                port_a=port_a,
                port_b=port_b,
                next_step="Retest under active PRBS soak (prbs_soak) or traffic (traffic_hot) load",
                reasons=["cold_idle never qualifies a passing baseline"],
                stages=ordered_stages,
            )
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Reproduce fault on {port_a} under active load before swap isolation",
            reasons=["t0 passed without reproducing a fault"],
            stages=ordered_stages,
        )

    # Stage T1: clean/reseat retest of suspect module X on port A.
    t1 = evaluated.get("t1")
    if t1 is None:
        step = (
            f"Clean ferrules, reseat module {suspect_sn} in {port_a}, "
            f"and capture t1 under {t0.load_state}"
            if media_type == "OPTICAL"
            else (
                f"Reseat {media_type} {suspect_sn} in {port_a} "
                f"and capture t1 under {t0.load_state}"
            )
        )
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=step,
            reasons=["missing t1 clean/reseat retest stage"],
            stages=ordered_stages,
        )

    if t1.module_sn != suspect_sn or t1.port != port_a:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t1 with suspect module {suspect_sn} still in {port_a}",
            reasons=[
                f"t1 role mismatch: got module {t1.module_sn} on {t1.port}, "
                f"expected {suspect_sn} on {port_a}"
            ],
            stages=ordered_stages,
        )

    if t1.outcome == "ESCALATE":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Resolve escalated t1 telemetry ({t1.verdict_action}) before continuing",
            reasons=[f"t1 capture escalated ({t1.verdict_action})"],
            stages=ordered_stages,
        )

    if t1.outcome == "PASS" and t1.load_state == "cold_idle":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                f"Retest t1 on {port_a} under active PRBS soak (prbs_soak) "
                "or live traffic (traffic_hot) load"
            ),
            reasons=["cold_idle never qualifies a passing retest (t1)"],
            stages=ordered_stages,
        )

    if t1.load_state != t0.load_state:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t1 on {port_a} under matching load_state {t0.load_state}",
            reasons=[
                f"load_state mismatch between t0 ({t0.load_state}) and t1 ({t1.load_state})"
            ],
            stages=ordered_stages,
        )

    if t1.outcome == "PASS":
        cleared_ok = t1.cleaned if media_type == "OPTICAL" else t1.reseated
        if cleared_ok:
            action_desc = "ferrule cleaning" if media_type == "OPTICAL" else "cable/module reseat"
            return IsolationVerdict(
                case_id=case_id,
                profile_sha256=bundle.sha256,
                schema_version=bundle.schema_version,
                media_type=media_type,
                suspect_module_sn=suspect_sn,
                control_module_sn=control_sn,
                port_a=port_a,
                port_b=port_b,
                verdict="CLEARED_BY_CLEANING_OR_RESEAT",
                rma_recommended=False,
                exit_code=EXIT_PASS,
                next_physical_step="No RMA required; monitor link stability after remediation",
                reasons=(
                    f"t0 failed and t1 passed under {t1.load_state} after {action_desc}",
                ),
                stages=tuple(ordered_stages),
            )
        req_flag = "cleaned=true" if media_type == "OPTICAL" else "reseated=true"
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                f"Document physical remediation ({req_flag}) and soak under active load, "
                "or proceed to A/B control swap"
            ),
            reasons=[
                f"t1 passed without documented {req_flag} for {media_type}; "
                "cannot distinguish cleaning fix from intermittent fault"
            ],
            stages=ordered_stages,
        )

    # Stage Control: known-good module Y on port B.
    control = evaluated.get("control")
    if control is None:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                f"Verify known-good control module Y on port B under {t0.load_state} "
                "before performing A/B swap"
            ),
            reasons=["t1 still failed; missing verified control stage (Y on port B)"],
            stages=ordered_stages,
        )

    if control.module_sn == suspect_sn or control.port == port_a:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step="Use a distinct known-good control module Y and distinct port B",
            reasons=["control stage must use a different module_sn and port than t0"],
            stages=ordered_stages,
        )

    if control.module_sn != control_sn or control.port != port_b:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture control stage with {control_sn} on {port_b}",
            reasons=[
                f"control role mismatch: got module {control.module_sn} on {control.port}, "
                f"expected {control_sn} on {port_b}"
            ],
            stages=ordered_stages,
        )

    if control.load_state == "cold_idle":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                f"Retest control module {control_sn} on {port_b} under active PRBS soak "
                "(prbs_soak) or live traffic (traffic_hot) load"
            ),
            reasons=["cold_idle never qualifies control verification"],
            stages=ordered_stages,
        )

    if control.load_state != t0.load_state:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture control on {port_b} under matching load_state {t0.load_state}",
            reasons=[
                f"load_state mismatch between t0 ({t0.load_state}) and "
                f"control ({control.load_state})"
            ],
            stages=ordered_stages,
        )

    if control.outcome != "PASS":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step="Select a verified healthy control module Y and port B before swapping",
            reasons=[f"control stage on {port_b} did not pass (outcome={control.outcome})"],
            stages=ordered_stages,
        )

    # Stages T2A (Y on A) and T2B (X on B).
    t2a = evaluated.get("t2a")
    t2b = evaluated.get("t2b")
    if t2a is None or t2b is None:
        missing = [s for s, obj in (("t2a", t2a), ("t2b", t2b)) if obj is None]
        if t2a is None and t2b is None:
            step = (
                f"Swap modules: install {control_sn} in {port_a} (t2a) and "
                f"{suspect_sn} in {port_b} (t2b), then capture both under {t0.load_state}"
            )
        elif t2a is None:
            step = (
                f"Install control module {control_sn} in {port_a} "
                f"and capture t2a under {t0.load_state}"
            )
        else:
            step = (
                f"Install suspect module {suspect_sn} in {port_b} "
                f"and capture t2b under {t0.load_state}"
            )
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=step,
            reasons=[f"incomplete A/B swap: missing {', '.join(missing)}"],
            stages=ordered_stages,
        )

    if t2a.module_sn != control_sn or t2a.port != port_a:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t2a with control module {control_sn} installed in {port_a}",
            reasons=[
                f"t2a role mismatch: got module {t2a.module_sn} on {t2a.port}, "
                f"expected {control_sn} on {port_a}"
            ],
            stages=ordered_stages,
        )

    if t2b.module_sn != suspect_sn or t2b.port != port_b:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t2b with suspect module {suspect_sn} installed in {port_b}",
            reasons=[
                f"t2b role mismatch: got module {t2b.module_sn} on {t2b.port}, "
                f"expected {suspect_sn} on {port_b}"
            ],
            stages=ordered_stages,
        )

    if t2a.outcome == "ESCALATE" or t2b.outcome == "ESCALATE":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step="Resolve escalated swap telemetry before issuing RMA decision",
            reasons=[f"swap telemetry escalated (t2a={t2a.outcome}, t2b={t2b.outcome})"],
            stages=ordered_stages,
        )

    if (t2a.outcome == "PASS" and t2a.load_state == "cold_idle") or (
        t2b.outcome == "PASS" and t2b.load_state == "cold_idle"
    ):
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                "Retest t2a and t2b under active PRBS soak (prbs_soak) "
                "or live traffic (traffic_hot)"
            ),
            reasons=["cold_idle never qualifies a passing swap retest"],
            stages=ordered_stages,
        )

    if t2a.load_state != t0.load_state or t2b.load_state != t0.load_state:
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=f"Recapture t2a and t2b under matching load_state {t0.load_state}",
            reasons=[
                f"load_state mismatch across swap stages (t0={t0.load_state}, "
                f"t2a={t2a.load_state}, t2b={t2b.load_state})"
            ],
            stages=ordered_stages,
        )

    if t2a.outcome == "PASS" and t2b.outcome == "FAIL":
        return IsolationVerdict(
            case_id=case_id,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            media_type=media_type,
            suspect_module_sn=suspect_sn,
            control_module_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            verdict="FAULT_FOLLOWED_MODULE_RMA_OPTIC",
            rma_recommended=True,
            exit_code=EXIT_ACTION,
            next_physical_step=(
                f"RMA suspect module {suspect_sn}; {port_a} passed with control {control_sn}"
            ),
            reasons=(
                f"fault followed module {suspect_sn} from {port_a} to {port_b}",
                f"control module {control_sn} passed on {port_a} under {t0.load_state}",
            ),
            stages=tuple(ordered_stages),
        )

    if t2a.outcome == "FAIL" and t2b.outcome == "PASS":
        return IsolationVerdict(
            case_id=case_id,
            profile_sha256=bundle.sha256,
            schema_version=bundle.schema_version,
            media_type=media_type,
            suspect_module_sn=suspect_sn,
            control_module_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            verdict="FAULT_STAYED_ON_PORT_OR_TRUNK",
            rma_recommended=False,
            exit_code=EXIT_ACTION,
            next_physical_step=(
                f"Do NOT RMA module {suspect_sn}; inspect cage, trunk fiber, "
                f"patch panel, and far-end on {port_a}"
            ),
            reasons=(
                f"fault stayed on {port_a} with known-good control module {control_sn}",
                f"suspect module {suspect_sn} passed on {port_b} under {t0.load_state}",
            ),
            stages=tuple(ordered_stages),
        )

    if t2a.outcome == "FAIL" and t2b.outcome == "FAIL":
        return _indeterminate(
            case_id=case_id,
            bundle=bundle,
            media_type=media_type,
            suspect_sn=suspect_sn,
            control_sn=control_sn,
            port_a=port_a,
            port_b=port_b,
            next_step=(
                "Escalate for dual-fault inspection across both modules, host ports, "
                "and shared trunk/power infrastructure"
            ),
            reasons=["both t2a and t2b failed after swap (dual fault or shared infrastructure)"],
            stages=ordered_stages,
        )

    return _indeterminate(
        case_id=case_id,
        bundle=bundle,
        media_type=media_type,
        suspect_sn=suspect_sn,
        control_sn=control_sn,
        port_a=port_a,
        port_b=port_b,
        next_step=(
            "Run extended PRBS soak on both ports to determine whether fault cleared "
            "by reseat or is intermittent"
        ),
        reasons=["both t2a and t2b passed after swap; fault did not stay isolated"],
        stages=ordered_stages,
    )
