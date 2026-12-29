"""Tests for non-short-circuit fault evaluation, all rack fixtures, and queue sorting."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from optic_link_triage.engine import (
    analyze_file,
    evaluate_queue,
    evaluate_telemetry,
    sort_queue_verdicts,
)
from optic_link_triage.models import FECMetrics, LaneDOM, PortTelemetry
from optic_link_triage.profiles import load_profiles

ROOT = Path(__file__).resolve().parents[1]
RACK = ROOT / "fixtures" / "rack"


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_profiles(ROOT / "profiles.toml")

    def test_all_nine_rack_fixtures(self) -> None:
        expected = {
            "port-01-healthy-800g-dr8.txt": ("PASS", "NO_ACTION", 0),
            "port-02-dirty-mpo-lane3-skew.txt": (
                "CRITICAL",
                "CLEAN_OR_REPLACE_MPO_PATCH_LANE",
                10,
            ),
            "port-03-trunk-attenuation-400g-dr4.txt": (
                "WARN",
                "TEST_TRUNK_AND_PATCH_PANEL_LOSS",
                10,
            ),
            "port-04-prefec-ber-cliff-kp4.txt": (
                "CRITICAL",
                "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS",
                10,
            ),
            "port-05-laser-bias-drift-sr8.txt": (
                "CRITICAL",
                "REPLACE_LOCAL_TRANSCEIVER",
                10,
            ),
            "port-06-eos-multilane-crc-flaps.txt": (
                "CRITICAL",
                "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS",
                10,
            ),
            "port-07-all-lane-los-trunk.txt": (
                "CRITICAL",
                "INSPECT_TRUNK_FIBER_OR_REMOTE_TX",
                10,
            ),
            "port-08-multi-fault-conflict.txt": (
                "ESCALATE_HUMAN",
                "ESCALATE_MULTI_FAULT_CONFLICT",
                20,
            ),
            "port-09-corrupt-eeprom.txt": (
                "ESCALATE_HUMAN",
                "ESCALATE_INCOMPLETE_TELEMETRY",
                20,
            ),
        }
        for filename, (exp_status, exp_action, exp_exit) in expected.items():
            with self.subTest(fixture=filename):
                verdict = analyze_file(RACK / filename, self.bundle)
                self.assertEqual(verdict.status, exp_status)
                self.assertEqual(verdict.action, exp_action)
                self.assertEqual(verdict.exit_code, exp_exit)
                self.assertEqual(verdict.profile_sha256, self.bundle.sha256)
                if exp_status == "ESCALATE_HUMAN":
                    self.assertEqual(verdict.confidence, 0.0)

    def test_mpo_edge_cluster_annotation_for_adjacent_lanes(self) -> None:
        rx_vals = [-1.4, -1.5, -1.4, -1.6, -1.5, -1.6, -11.5, -12.1]
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=rx_vals[i])
            for i in range(8)
        )
        tel = PortTelemetry(
            link_id="edge-cluster",
            parser_format="ethtool",
            profile_name="800G-DR8",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.action, "CLEAN_OR_REPLACE_MPO_PATCH_LANE")
        self.assertEqual(dict(verdict.annotations).get("mpo_edge_cluster"), True)

    def test_all_lane_los_with_local_tx_dark_and_low_bias(self) -> None:
        lanes = tuple(
            LaneDOM(
                lane=i + 1,
                tx_bias_ma=0.0,
                tx_dbm=-40.0,
                rx_dbm=-40.0,
                is_los=True,
                tx_los=True,
            )
            for i in range(4)
        )
        tel = PortTelemetry(
            link_id="local-dark",
            parser_format="ethtool",
            profile_name="400G-DR4",
            temperature_c=38.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.fault_group, "local_tx_disabled")
        self.assertEqual(verdict.action, "CHECK_TX_ENABLE_AND_RESEAT_MODULE")

    def test_standalone_thermal_overheat_when_bias_normal(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5)
            for i in range(4)
        )
        tel = PortTelemetry(
            link_id="hot-mod",
            parser_format="ethtool",
            profile_name="400G-DR4",
            temperature_c=77.5,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.fault_group, "module_thermal_overheat")
        self.assertEqual(verdict.action, "CHECK_CHASSIS_COOLING_AND_AIRFLOW")

    def test_fec_warn_band(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5)
            for i in range(4)
        )
        tel = PortTelemetry(
            link_id="ber-warn",
            parser_format="mlxlink",
            profile_name="400G-DR4",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(raw_pre_fec_ber=2.5e-5, effective_ber=0.0, effective_physical_errors=0),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "WARN")
        self.assertEqual(verdict.action, "SCHEDULE_OPTICAL_CLEAN_AND_MONITOR")

    def test_multi_fault_does_not_short_circuit(self) -> None:
        lanes = tuple(
            LaneDOM(
                lane=i + 1,
                tx_bias_ma=19.0 if i == 4 else 6.5,
                tx_dbm=-8.2 if i == 4 else -1.2,
                rx_dbm=-12.8 if i == 1 else -1.5,
            )
            for i in range(8)
        )
        tel = PortTelemetry(
            link_id="combo",
            parser_format="ethtool",
            profile_name="800G-SR8",
            temperature_c=42.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "ESCALATE_HUMAN")
        self.assertEqual(verdict.action, "ESCALATE_MULTI_FAULT_CONFLICT")
        self.assertEqual(verdict.confidence, 0.0)
        groups = {m.fault_group for m in verdict.matches}
        self.assertEqual(groups, {"single_lane_fiber_fault", "local_laser_degradation"})

    def test_queue_ordering_and_tie_breakers(self) -> None:
        report = evaluate_queue(RACK, self.bundle)
        self.assertEqual(report.total_ports, 9)
        self.assertEqual(report.healthy_count, 1)
        self.assertEqual(report.action_count, 6)
        self.assertEqual(report.escalate_count, 2)
        self.assertEqual(report.max_exit_code, 20)
        scores = [v.priority_score for v in report.verdicts]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(report.verdicts[-1].link_id, "port-01-healthy-800g-dr8")

        # Tie-break: same score prefers link_down, then uncorrectable_delta, then link_id.
        base_verdict = analyze_file(RACK / "port-01-healthy-800g-dr8.txt", self.bundle)
        from dataclasses import replace

        a = replace(
            base_verdict,
            link_id="z",
            priority_score=50.0,
            is_link_down=True,
            uncorrectable_delta=0,
        )
        b = replace(
            base_verdict,
            link_id="a",
            priority_score=50.0,
            is_link_down=False,
            uncorrectable_delta=9,
        )
        c = replace(
            base_verdict,
            link_id="b",
            priority_score=50.0,
            is_link_down=False,
            uncorrectable_delta=9,
        )
        ordered = sort_queue_verdicts([c, b, a])
        self.assertEqual([v.link_id for v in ordered], ["z", "a", "b"])

    def test_multi_lane_rx_dead_zone_never_passes(self) -> None:
        # 3/8 lanes LOS (fails 75% sibling rule and fails uniform spread rule).
        rx_3los = [-40.0, -40.0, -40.0, -1.5, -1.4, -1.6, -1.5, -1.4]
        tel_3los = PortTelemetry(
            link_id="three-los",
            parser_format="ethtool",
            profile_name="800G-DR8",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=tuple(
                LaneDOM(
                    lane=i + 1,
                    tx_bias_ma=54.0,
                    tx_dbm=0.2,
                    rx_dbm=rx_3los[i],
                    is_los=rx_3los[i] <= -39.9,
                )
                for i in range(8)
            ),
            fec=FECMetrics(),
        )
        v1 = evaluate_telemetry(tel_3los, self.bundle)
        self.assertEqual(v1.status, "CRITICAL")
        self.assertEqual(v1.action, "INSPECT_MPO_AND_TRUNK_MULTI_LANE_LOSS")

        # 8/8 lanes below LA with spread > 2.5 dB.
        rx_wide = [-10.0, -10.5, -11.0, -11.5, -12.0, -12.5, -13.0, -13.5]
        tel_wide = PortTelemetry(
            link_id="wide-low",
            parser_format="ethtool",
            profile_name="800G-DR8",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=tuple(
                LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=rx_wide[i])
                for i in range(8)
            ),
            fec=FECMetrics(),
        )
        v2 = evaluate_telemetry(tel_wide, self.bundle)
        self.assertEqual(v2.status, "CRITICAL")
        self.assertEqual(v2.action, "INSPECT_MPO_AND_TRUNK_MULTI_LANE_LOSS")

    def test_high_rx_low_temp_standalone_tx_bias_and_unmasked_overheat(self) -> None:
        base_lanes = [
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5) for i in range(4)
        ]

        # High Rx alarm below damage threshold.
        hi_rx = [LaneDOM(lane=1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=4.7), *base_lanes[1:]]
        v_hi = evaluate_telemetry(
            PortTelemetry(
                link_id="hi-rx",
                parser_format="ethtool",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=tuple(hi_rx),
                fec=FECMetrics(),
            ),
            self.bundle,
        )
        self.assertEqual(v_hi.action, "CHECK_OPTICAL_POWER_AND_ATTENUATION")
        self.assertEqual(v_hi.status, "CRITICAL")

        # Low temp warning and alarm.
        v_cold = evaluate_telemetry(
            PortTelemetry(
                link_id="cold",
                parser_format="ethtool",
                profile_name="400G-DR4",
                temperature_c=-2.0,
                voltage_v=3.30,
                lanes=tuple(base_lanes),
                fec=FECMetrics(),
            ),
            self.bundle,
        )
        self.assertEqual(v_cold.fault_group, "module_temp_low")
        self.assertEqual(v_cold.status, "CRITICAL")

        # Standalone Tx low alarm with normal bias.
        lo_tx = [LaneDOM(lane=1, tx_bias_ma=54.0, tx_dbm=-6.5, rx_dbm=-1.5), *base_lanes[1:]]
        v_tx = evaluate_telemetry(
            PortTelemetry(
                link_id="lo-tx",
                parser_format="ethtool",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=tuple(lo_tx),
                fec=FECMetrics(),
            ),
            self.bundle,
        )
        self.assertEqual(v_tx.action, "REPLACE_LOCAL_TRANSCEIVER")

        # Overheat MUST fire even when one lane has bias_high_warn (without laser degradation).
        warn_bias = [LaneDOM(lane=1, tx_bias_ma=112.0, tx_dbm=0.2, rx_dbm=-1.5), *base_lanes[1:]]
        v_hot = evaluate_telemetry(
            PortTelemetry(
                link_id="hot-bias-warn",
                parser_format="ethtool",
                profile_name="400G-DR4",
                temperature_c=76.5,
                voltage_v=3.30,
                lanes=tuple(warn_bias),
                fec=FECMetrics(),
            ),
            self.bundle,
        )
        self.assertEqual(v_hot.fault_group, "module_thermal_overheat")

    def test_nonzero_mac_symbol_errors_and_link_down_never_pass(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5) for i in range(4)
        )
        v_fcs = evaluate_telemetry(
            PortTelemetry(
                link_id="fcs-only",
                parser_format="eos",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=lanes,
                fec=FECMetrics(fcs_errors=7, flap_count=1),
            ),
            self.bundle,
        )
        self.assertEqual(v_fcs.status, "CRITICAL")
        self.assertEqual(v_fcs.fault_group, "fec_ber_cliff")
        self.assertGreater(v_fcs.priority_score, 65.0)

        for state in ("DISABLE", "LINKDOWN", "NO_CARRIER"):
            with self.subTest(state=state):
                v_dn = evaluate_telemetry(
                    PortTelemetry(
                        link_id=f"dn-{state.lower()}",
                        parser_format="mlxlink",
                        profile_name="400G-DR4",
                        temperature_c=40.0,
                        voltage_v=3.30,
                        lanes=lanes,
                        fec=FECMetrics(),
                        link_state=state,
                    ),
                    self.bundle,
                )
                self.assertEqual(v_dn.status, "CRITICAL")
                self.assertEqual(v_dn.action, "VERIFY_PORT_ADMIN_STATE_AND_REMOTE_LINK")

    def test_nonzero_effective_ber_and_errors_trigger_critical(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5) for i in range(4)
        )
        v = evaluate_telemetry(
            PortTelemetry(
                link_id="eff-err",
                parser_format="mlxlink",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=lanes,
                fec=FECMetrics(
                    raw_pre_fec_ber=8.0e-5,
                    effective_ber=2.1e-10,
                    effective_physical_errors=14,
                ),
            ),
            self.bundle,
        )
        self.assertEqual(v.status, "CRITICAL")
        self.assertEqual(v.action, "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS")

    def test_pass_score_is_always_zero_even_with_subthreshold_flaps(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5) for i in range(4)
        )
        v = evaluate_telemetry(
            PortTelemetry(
                link_id="pass-flaps-1",
                parser_format="ethtool",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=lanes,
                fec=FECMetrics(flap_count=1),
            ),
            self.bundle,
        )
        self.assertEqual(v.status, "PASS")
        self.assertEqual(v.priority_score, 0.0)

    def test_parse_warnings_propagate_to_verdict(self) -> None:
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=-1.5) for i in range(4)
        )
        v = evaluate_telemetry(
            PortTelemetry(
                link_id="warn-prop",
                parser_format="eos",
                profile_name="400G-DR4",
                temperature_c=40.0,
                voltage_v=3.30,
                lanes=lanes,
                fec=FECMetrics(),
                parse_warnings=("counter_reset:uncorrectable_cw",),
            ),
            self.bundle,
        )
        self.assertEqual(v.parse_warnings, ("counter_reset:uncorrectable_cw",))

    def test_prbs_lane_sync_loss_invalidates_zero_ber_and_never_passes(self) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-prbs31-glued-sync-loss.txt"
        verdict = analyze_file(fixture, self.bundle)
        self.assertEqual(verdict.status, "CRITICAL")
        self.assertEqual(verdict.fault_group, "fec_ber_cliff")
        self.assertEqual(verdict.action, "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS")
        self.assertEqual(verdict.exit_code, 10)
        self.assertFalse(verdict.is_link_down)
        self.assertTrue(any(m.detector == "prbs_lane_sync_loss" for m in verdict.matches))
        self.assertTrue(any("0.0 BER invalidated" in ev for ev in verdict.evidence))

    def test_fpp_dac_high_ber_and_healthy_dac_no_dom_not_all_los(self) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-fpp-400g-cr8-high-ber.txt"
        verdict = analyze_file(fixture, self.bundle)
        self.assertEqual(verdict.status, "CRITICAL")
        self.assertEqual(verdict.fault_group, "fec_ber_cliff")
        self.assertEqual(verdict.action, "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS")
        self.assertEqual(verdict.exit_code, 10)
        self.assertFalse(verdict.is_link_down)

        healthy_dac = PortTelemetry(
            link_id="dac-ok",
            parser_format="switch_ber",
            profile_name="800G-DR8",
            temperature_c=None,
            voltage_v=None,
            lanes=(),
            fec=FECMetrics(
                raw_pre_fec_ber=1.2e-8,
                per_lane_pre_fec_ber=(1.2e-8,) * 8,
            ),
            media_type="DAC",
            has_dom=False,
        )
        v_ok = evaluate_telemetry(healthy_dac, self.bundle)
        self.assertEqual(v_ok.status, "PASS")
        self.assertEqual(v_ok.exit_code, 0)
        self.assertFalse(v_ok.is_link_down)
        self.assertEqual(v_ok.priority_score, 0.0)

    def test_local_laser_degradation_adds_swap_confirmation_annotation(self) -> None:
        verdict = analyze_file(RACK / "port-05-laser-bias-drift-sr8.txt", self.bundle)
        self.assertEqual(verdict.action, "REPLACE_LOCAL_TRANSCEIVER")
        self.assertEqual(dict(verdict.annotations).get("requires_swap_confirmation"), True)

    def test_dual_pf_shared_dom_inheritance_in_queue(self) -> None:
        pf0 = """
# link_id: port-dual-pf0
# profile: 400G-DR4
State                          : Active
Width                          : 4x
Module Serial Number           : SN-SHARED-9001
PF Index                       : 0
Temperature [C]                : 41.0
Voltage [mV]                   : 3300.0
TX Bias Current [mA]           : 50.0, 50.1, 49.9, 50.2
TX Power [dBm]                 : 0.2, 0.3, 0.1, 0.2
RX Power [dBm]                 : -1.5, -1.6, -12.8, -1.5
Raw Physical BER               : 1.0E-8
Effective Physical BER         : 15E-255
Effective Physical Errors      : 0
"""
        pf1 = """
# link_id: port-dual-pf1
# profile: 400G-DR4
State                          : Active
Module Serial Number           : SN-SHARED-9001
PF Index                       : 1
Raw Physical BER               : 1.5E-8
Effective Physical BER         : 15E-255
Effective Physical Errors      : 0
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "pf0.txt").write_text(pf0, encoding="utf-8")
            (tmp_dir / "pf1.txt").write_text(pf1, encoding="utf-8")
            report = evaluate_queue(tmp_dir, self.bundle)
            by_id = {v.link_id: v for v in report.verdicts}
            self.assertEqual(by_id["port-dual-pf0"].action, "CLEAN_OR_REPLACE_MPO_PATCH_LANE")
            self.assertEqual(by_id["port-dual-pf1"].action, "CLEAN_OR_REPLACE_MPO_PATCH_LANE")
            self.assertIn(
                "shared_dom_inherited_from_primary_pf", by_id["port-dual-pf1"].parse_warnings
            )
            self.assertNotIn(
                "shared_dom_inherited_from_primary_pf", by_id["port-dual-pf0"].parse_warnings
            )

    def test_multisample_marginal_spike_fixture_gates_on_peak_with_transient_annotation(
        self,
    ) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-multisample-marginal-spike.txt"
        verdict = analyze_file(fixture, self.bundle)
        self.assertEqual(verdict.status, "WARN")
        self.assertEqual(verdict.fault_group, "fec_ber_cliff")
        self.assertEqual(verdict.action, "SCHEDULE_OPTICAL_CLEAN_AND_MONITOR")
        self.assertEqual(verdict.exit_code, 10)
        ann = dict(verdict.annotations)
        self.assertEqual(ann.get("ber_transient_spike"), True)
        self.assertEqual(ann.get("ber_sample_count"), 6)
        self.assertEqual(ann.get("peak_sample_index"), 3)
        self.assertAlmostEqual(float(ann["latest_pre_fec_ber"]), 1.96e-5, places=10)
        self.assertTrue(
            any(
                "peak_ber=5.05e-05 in sample 3/6 (latest=1.96e-05)" in ev
                for ev in verdict.evidence
            )
        )

    def test_multisample_critical_spike_dropping_below_critical_marks_transient(self) -> None:
        tel = PortTelemetry(
            link_id="crit-spike",
            parser_format="switch_ber",
            profile_name="800G-DR8",
            temperature_c=44.0,
            voltage_v=None,
            lanes=(),
            fec=FECMetrics(
                raw_pre_fec_ber=1.5e-4,
                per_lane_pre_fec_ber=(1.5e-4,) + (1.0e-8,) * 7,
                ber_sample_count=4,
                peak_sample_index=2,
                latest_pre_fec_ber=2.0e-5,
                sample_worst_bers=(1.2e-5, 1.5e-4, 4.0e-5, 2.0e-5),
            ),
            has_dom=False,
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "CRITICAL")
        self.assertEqual(verdict.exit_code, 10)
        ann = dict(verdict.annotations)
        self.assertEqual(ann.get("ber_transient_spike"), True)
        self.assertEqual(ann.get("ber_sample_count"), 4)
        self.assertEqual(ann.get("peak_sample_index"), 2)
        self.assertTrue(
            any(
                "peak_ber=1.50e-04 in sample 2/4 (latest=2.00e-05)" in ev
                for ev in verdict.evidence
            )
        )

    def test_multisample_steady_degradation_is_not_transient_spike(self) -> None:
        tel = PortTelemetry(
            link_id="steady-deg",
            parser_format="switch_ber",
            profile_name="800G-DR8",
            temperature_c=44.0,
            voltage_v=None,
            lanes=(),
            fec=FECMetrics(
                raw_pre_fec_ber=6.0e-5,
                per_lane_pre_fec_ber=(6.0e-5,) + (1.0e-8,) * 7,
                ber_sample_count=3,
                peak_sample_index=3,
                latest_pre_fec_ber=6.0e-5,
                sample_worst_bers=(2.0e-5, 4.0e-5, 6.0e-5),
            ),
            has_dom=False,
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "WARN")
        ann = dict(verdict.annotations)
        self.assertNotIn("ber_transient_spike", ann)
        self.assertEqual(ann.get("ber_sample_count"), 3)
        self.assertEqual(ann.get("peak_sample_index"), 3)
        self.assertAlmostEqual(float(ann["latest_pre_fec_ber"]), 6.0e-5, places=10)

    def test_eeprom_read_error_propagates_to_verdict_annotations(self) -> None:
        tel = PortTelemetry(
            link_id="ret7-eng",
            parser_format="switch_ber",
            profile_name="800G-DR8",
            temperature_c=None,
            voltage_v=None,
            lanes=(),
            fec=FECMetrics(
                raw_pre_fec_ber=1.2e-8,
                per_lane_pre_fec_ber=(1.2e-8,) * 8,
            ),
            has_dom=False,
            eeprom_read_error="ret=7",
            parse_warnings=("eeprom_read_error", "missing_or_invalid_module_serial"),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "PASS")
        self.assertEqual(dict(verdict.annotations).get("eeprom_read_error"), "ret=7")
        self.assertIn("eeprom_read_error", verdict.parse_warnings)


if __name__ == "__main__":
    unittest.main()
