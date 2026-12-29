"""Tests for per-bank skew, VCSEL vs EML thresholds, overdrive, and KP4 RS-FEC math."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from optic_link_triage.engine import evaluate_telemetry
from optic_link_triage.models import FECMetrics, LaneDOM, PortTelemetry
from optic_link_triage.physics import compute_physics, fec_headroom, rs544_cw_fail_prob
from optic_link_triage.profiles import ProfileValidationError, load_profiles

ROOT = Path(__file__).resolve().parents[1]


class PhysicsAndProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_profiles(ROOT / "profiles.toml")

    def test_2xfr4_bank_skew_isolation_prevents_false_alarm(self) -> None:
        # Bank 0 at -1.5 dBm, Bank 1 at -5.5 dBm: cross-bank delta is 4.0 dB (> 3.0 dB),
        # but each 4-lane CWDM bank has 0.0 dB internal skew and sits above -8.2 dBm LW.
        lanes = tuple(
            LaneDOM(
                lane=i,
                tx_bias_ma=54.0,
                tx_dbm=0.2,
                rx_dbm=-1.5 if i <= 4 else -5.5,
            )
            for i in range(1, 9)
        )
        tel = PortTelemetry(
            link_id="fr4-iso",
            parser_format="ethtool",
            profile_name="800G-2xFR4",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        summary = compute_physics(
            tel,
            self.bundle.profiles["800G-2xFR4"],
            self.bundle.env_defaults,
            self.bundle.fec_policy,
        )
        self.assertEqual(len(summary.banks), 2)
        self.assertEqual(summary.banks[0].lanes, (1, 2, 3, 4))
        self.assertEqual(summary.banks[1].lanes, (5, 6, 7, 8))
        self.assertEqual(summary.banks[0].rx_skew_db, 0.0)
        self.assertEqual(summary.banks[1].rx_skew_db, 0.0)

        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.status, "PASS")
        self.assertEqual(verdict.exit_code, 0)

    def test_2xfr4_detects_skew_within_second_bank_only(self) -> None:
        rx_vals = [-1.4, -1.5, -1.4, -1.6, -2.0, -2.1, -12.5, -2.2]
        lanes = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=rx_vals[i])
            for i in range(8)
        )
        tel = PortTelemetry(
            link_id="fr4-b1-skew",
            parser_format="ethtool",
            profile_name="800G-2xFR4",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes,
            fec=FECMetrics(),
        )
        verdict = evaluate_telemetry(tel, self.bundle)
        self.assertEqual(verdict.action, "CLEAN_OR_REPLACE_MPO_PATCH_LANE")
        self.assertEqual(verdict.exit_code, 10)
        assert verdict.physics is not None
        self.assertLess(verdict.physics.banks[0].rx_skew_db or 0.0, 1.0)
        self.assertGreater(verdict.physics.banks[1].rx_skew_db or 0.0, 10.0)

    def test_rs544_cw_fail_prob_reference_values(self) -> None:
        self.assertEqual(rs544_cw_fail_prob(0.0), 0.0)
        self.assertEqual(rs544_cw_fail_prob(1.0), 1.0)

        p_1e5 = rs544_cw_fail_prob(1.0e-5)
        p_1e4 = rs544_cw_fail_prob(1.0e-4)
        p_cliff = rs544_cw_fail_prob(2.4e-4)

        self.assertGreater(p_1e5, 0.0)
        self.assertLess(p_1e5, 1e-30)
        self.assertGreater(p_1e4, 1e-20)
        self.assertLess(p_1e4, 1e-16)
        # At IEEE 802.3 KP4 limit 2.4e-4, exact i.i.d. RS(544,514) CW failure rate is 8.1515734e-13.
        self.assertAlmostEqual(p_cliff * 1e13, 8.152, places=3)
        self.assertTrue(p_1e5 < p_1e4 < p_cliff)

        with self.assertRaises(ValueError):
            rs544_cw_fail_prob(-1e-6)
        with self.assertRaises(ValueError):
            rs544_cw_fail_prob(math.nan)

    def test_fec_headroom_decades(self) -> None:
        dec, ratio = fec_headroom(2.4e-5, 2.4e-4)
        self.assertAlmostEqual(dec or 0.0, 1.0, places=6)
        self.assertAlmostEqual(ratio or 0.0, 10.0, places=6)

        dec_neg, ratio_neg = fec_headroom(2.4e-3, 2.4e-4)
        self.assertAlmostEqual(dec_neg or 0.0, -1.0, places=6)
        self.assertAlmostEqual(ratio_neg or 0.0, 0.1, places=6)

        self.assertEqual(fec_headroom(0.0, 2.4e-4), (None, None))
        self.assertEqual(fec_headroom(None, 2.4e-4), (None, None))

    def test_vcsel_vs_eml_bias_thresholds(self) -> None:
        sr8 = self.bundle.profiles["800G-SR8"]
        dr8 = self.bundle.profiles["800G-DR8"]
        self.assertEqual(sr8.laser_tech, "vcsel")
        self.assertEqual(sr8.bias_ma.high_warn, 15.0)
        self.assertEqual(sr8.bias_ma.high_alarm, 18.0)
        self.assertEqual(dr8.laser_tech, "eml")
        self.assertEqual(dr8.bias_ma.high_warn, 110.0)
        self.assertEqual(dr8.bias_ma.high_alarm, 125.0)

    def test_rx_overdrive_damage_risk_boundary(self) -> None:
        lanes_at_limit = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=5.0 if i == 0 else -1.5)
            for i in range(4)
        )
        lanes_over = tuple(
            LaneDOM(lane=i + 1, tx_bias_ma=54.0, tx_dbm=0.2, rx_dbm=5.1 if i == 0 else -1.5)
            for i in range(4)
        )
        tel_at = PortTelemetry(
            link_id="od-at",
            parser_format="ethtool",
            profile_name="400G-DR4",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes_at_limit,
            fec=FECMetrics(),
        )
        tel_over = PortTelemetry(
            link_id="od-over",
            parser_format="ethtool",
            profile_name="400G-DR4",
            temperature_c=40.0,
            voltage_v=3.30,
            lanes=lanes_over,
            fec=FECMetrics(),
        )
        sum_at = compute_physics(
            tel_at,
            self.bundle.profiles["400G-DR4"],
            self.bundle.env_defaults,
            self.bundle.fec_policy,
        )
        sum_over = compute_physics(
            tel_over,
            self.bundle.profiles["400G-DR4"],
            self.bundle.env_defaults,
            self.bundle.fec_policy,
        )
        self.assertEqual(sum_at.overdrive_lanes, ())
        self.assertEqual(sum_over.overdrive_lanes, (1,))

    def test_profiles_reject_bool_as_int_and_unknown_keys(self) -> None:
        raw = (ROOT / "profiles.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            bad_bool = Path(tmp) / "bool.toml"
            bad_bool.write_text(raw.replace("schema_version = 1", "schema_version = true"), "utf-8")
            with self.assertRaises(ProfileValidationError):
                load_profiles(bad_bool)

            bad_key = Path(tmp) / "extra.toml"
            bad_key.write_text(raw + "\nextra_field = 123\n", "utf-8")
            with self.assertRaises(ProfileValidationError):
                load_profiles(bad_key)


if __name__ == "__main__":
    unittest.main()
