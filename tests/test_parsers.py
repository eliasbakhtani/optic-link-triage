"""Tests for ethtool, Arista EOS, and mlxlink parsers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from optic_link_triage.parsers import (
    LOS_DBM,
    MAX_INPUT_BYTES,
    TelemetryParseError,
    parse_optical_power,
    parse_telemetry_file,
    parse_telemetry_text,
)
from optic_link_triage.profiles import load_profiles

ROOT = Path(__file__).resolve().parents[1]


class ParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_profiles(ROOT / "profiles.toml")

    def test_optical_power_los_vs_zero_dbm(self) -> None:
        self.assertEqual(parse_optical_power("-40.0 dBm", "rx", "p"), (LOS_DBM, True))
        self.assertEqual(parse_optical_power("-39.95 dBm", "rx", "p"), (LOS_DBM, True))
        self.assertEqual(parse_optical_power("-inf dBm", "rx", "p"), (LOS_DBM, True))
        self.assertEqual(parse_optical_power("LOS", "rx", "p"), (LOS_DBM, True))
        self.assertEqual(parse_optical_power("0.0000 mW", "rx", "p"), (LOS_DBM, True))
        self.assertEqual(parse_optical_power("0.0000 mW / -inf dBm", "rx", "p"), (LOS_DBM, True))

        # 0.0 dBm == 1.0 mW is healthy optical power, not LOS.
        dbm, is_los = parse_optical_power("0.00 dBm", "rx", "p")
        self.assertEqual(dbm, 0.0)
        self.assertFalse(is_los)

        dbm_mw, is_los_mw = parse_optical_power("1.0000 mW", "rx", "p")
        self.assertAlmostEqual(dbm_mw, 0.0, places=6)
        self.assertFalse(is_los_mw)

    def test_optical_power_rejects_nan_pos_inf_and_negative_mw(self) -> None:
        for bad in (
            "NaN dBm",
            "+inf dBm",
            "inf dBm",
            "-0.05 mW",
            "NaN mW / -1.0 dBm",
            "1.0000 mW / -3.00 dBm",
            "0.0000 mW / -1.00 dBm",
            "1.0000 mW / bogus",
        ):
            with self.subTest(bad=bad), self.assertRaises(TelemetryParseError):
                parse_optical_power(bad, "rx", "p")

    def test_ethtool_module_threshold_overrides(self) -> None:
        text = """
# profile: 400G-DR4
Module temperature : 40.0 degrees C / 104.0 degrees F
Module voltage : 3.30 V
Module temperature high alarm threshold : 80.0 degrees C
Module temperature high warning threshold : 75.0 degrees C
Module temperature low warning threshold : 0.0 degrees C
Module temperature low alarm threshold : -5.0 degrees C
Laser bias current (Channel 1) : 50.0 mA
Laser bias current (Channel 2) : 50.0 mA
Laser bias current (Channel 3) : 50.0 mA
Laser bias current (Channel 4) : 50.0 mA
Laser output power (Channel 1) : 1.0000 mW / 0.00 dBm
Laser output power (Channel 2) : 1.0000 mW / 0.00 dBm
Laser output power (Channel 3) : 1.0000 mW / 0.00 dBm
Laser output power (Channel 4) : 1.0000 mW / 0.00 dBm
Receiver signal average optical power (Channel 1) : 0.7079 mW / -1.50 dBm
Receiver signal average optical power (Channel 2) : 0.7079 mW / -1.50 dBm
Receiver signal average optical power (Channel 3) : 0.7079 mW / -1.50 dBm
Receiver signal average optical power (Channel 4) : 0.7079 mW / -1.50 dBm
"""
        tel = parse_telemetry_text(text, self.bundle, link_id="ov-test")
        self.assertIsNotNone(tel.overrides)
        assert tel.overrides is not None
        assert tel.overrides.temp_c is not None
        self.assertEqual(tel.overrides.temp_c.high_alarm, 80.0)
        self.assertEqual(tel.overrides.temp_c.low_alarm, -5.0)

    def test_mlxlink_sentinel_effective_ber_is_zero(self) -> None:
        text = """
# profile: 400G-DR4
State                          : Active
Width                          : 4x
Temperature [C]                : 40.0
Voltage [mV]                   : 3300.0
TX Bias Current [mA]           : 50.0, 50.1, 49.9, 50.2
TX Power [dBm]                 : 0.2, 0.3, 0.1, 0.2
RX Power [dBm]                 : -1.5, -1.6, -1.4, -1.5
Raw Physical BER               : 1.2E-7
Effective Physical BER         : 15E-255
Effective Physical Errors      : 0
"""
        tel = parse_telemetry_text(text, self.bundle, link_id="mlx-sentinel")
        self.assertEqual(tel.parser_format, "mlxlink")
        self.assertEqual(tel.fec.effective_ber, 0.0)
        self.assertAlmostEqual(tel.voltage_v, 3.3, places=6)

    def test_mlxlink_zero_based_lanes_normalized(self) -> None:
        text = """
# profile: 400G-DR4
State : Active
Temperature [C] : 39.0
Voltage [V] : 3.30
TX Bias Current (Lane 0) : 50.0 mA
TX Bias Current (Lane 1) : 50.1 mA
TX Bias Current (Lane 2) : 50.2 mA
TX Bias Current (Lane 3) : 50.3 mA
TX Power (Lane 0) : 0.2 dBm
TX Power (Lane 1) : 0.2 dBm
TX Power (Lane 2) : 0.2 dBm
TX Power (Lane 3) : 0.2 dBm
RX Power (Lane 0) : -1.5 dBm
RX Power (Lane 1) : -1.5 dBm
RX Power (Lane 2) : -1.5 dBm
RX Power (Lane 3) : -1.5 dBm
"""
        tel = parse_telemetry_text(text, self.bundle, link_id="mlx-z", parser_format="mlxlink")
        self.assertEqual([ln.lane for ln in tel.lanes], [1, 2, 3, 4])

    def test_eos_comma_ints_and_baseline_delta(self) -> None:
        capture = """
# profile: 400G-DR4
show interfaces transceiver dom
Et1/1/1
  Temperature: 40.5 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   52.0      0.20           -1.50
  2   52.2      0.10           -1.60
  3   51.9      0.30           -1.40
  4   52.1      0.20           -1.55

show interfaces counters errors
Port     FCS    Align  Symbol  Rx     Tx  Flaps
Et1/1/1  1,250  3      4,900   1,253  0   2
Uncorrectable CW: 15
"""
        with tempfile.TemporaryDirectory() as tmp:
            cap_path = Path(tmp) / "eos.txt"
            base_path = Path(tmp) / "base.json"
            cap_path.write_text(capture, encoding="utf-8")
            base_path.write_text(
                json.dumps({"fcs_errors": 1200, "uncorrectable_cw": 10, "flap_count": 1}),
                encoding="utf-8",
            )
            tel = parse_telemetry_file(cap_path, self.bundle, baseline_path=base_path)
            self.assertEqual(tel.parser_format, "eos")
            self.assertEqual(tel.fec.fcs_errors, 50)
            self.assertEqual(tel.fec.align_errors, 3)
            self.assertEqual(tel.fec.symbol_errors, 4900)
            self.assertEqual(tel.fec.delta_uncorrectable_cw, 5)
            self.assertEqual(tel.fec.flap_count, 1)

    def test_eos_counter_reset_warning(self) -> None:
        capture = """
# profile: 400G-DR4
Et1/1/1
  Temperature: 40.5 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   52.0      0.20           -1.50
  2   52.2      0.10           -1.60
  3   51.9      0.30           -1.40
  4   52.1      0.20           -1.55
Uncorrectable CW: 2
"""
        with tempfile.TemporaryDirectory() as tmp:
            cap_path = Path(tmp) / "eos.txt"
            base_path = Path(tmp) / "base.json"
            cap_path.write_text(capture, encoding="utf-8")
            base_path.write_text(json.dumps({"uncorrectable_cw": 10}), encoding="utf-8")
            tel = parse_telemetry_file(cap_path, self.bundle, baseline_path=base_path)
            self.assertEqual(tel.fec.delta_uncorrectable_cw, 0)
            self.assertIn("counter_reset:uncorrectable_cw", tel.parse_warnings)

    def test_rejects_duplicate_and_gapped_lanes(self) -> None:
        dup = """
# profile: 400G-DR4
Module temperature : 40.0 degrees C
Module voltage : 3.30 V
Laser bias current (Channel 1) : 50.0 mA
Laser bias current (Channel 1) : 50.0 mA
Laser output power (Channel 1) : 0.2 dBm
Receiver signal average optical power (Channel 1) : -1.5 dBm
"""
        with self.assertRaises(TelemetryParseError) as ctx_dup:
            parse_telemetry_text(dup, self.bundle, link_id="dup")
        self.assertEqual(ctx_dup.exception.reason_code, "duplicate_lane")

        gap = """
# profile: 400G-DR4
Et1/1/1
  Temperature: 40.0 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   52.0      0.20           -1.50
  2   52.0      0.20           -1.50
  3   52.0      0.20           -1.50
  5   52.0      0.20           -1.50
"""
        with self.assertRaises(TelemetryParseError) as ctx_gap:
            parse_telemetry_text(gap, self.bundle, link_id="gap")
        self.assertEqual(ctx_gap.exception.reason_code, "gapped_lanes")

    def test_rejects_lane_count_mismatch(self) -> None:
        short = """
# profile: 800G-DR8
Module temperature : 40.0 degrees C
Module voltage : 3.30 V
Laser bias current (Channel 1) : 50.0 mA
Laser output power (Channel 1) : 0.2 dBm
Receiver signal average optical power (Channel 1) : -1.5 dBm
"""
        with self.assertRaises(TelemetryParseError) as ctx:
            parse_telemetry_text(short, self.bundle, link_id="short")
        self.assertEqual(ctx.exception.reason_code, "lane_count_mismatch")

    def test_rejects_nan_and_inf_in_env_and_ber(self) -> None:
        nan_temp = """
# profile: 400G-DR4
Module temperature : NaN degrees C
Module voltage : 3.30 V
"""
        with self.assertRaises(TelemetryParseError):
            parse_telemetry_text(nan_temp, self.bundle, link_id="nan")

        inf_ber = """
# profile: 400G-DR4
State : Active
Temperature [C] : 40.0
Voltage [V] : 3.30
TX Bias Current [mA] : 50, 50, 50, 50
TX Power [dBm] : 0.2, 0.2, 0.2, 0.2
RX Power [dBm] : -1.5, -1.5, -1.5, -1.5
Raw Physical BER : inf
"""
        with self.assertRaises(TelemetryParseError):
            parse_telemetry_text(inf_ber, self.bundle, link_id="inf-ber")

    def test_enforces_10mib_file_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "huge.txt"
            with big.open("wb") as fh:
                fh.seek(MAX_INPUT_BYTES)
                fh.write(b"x")
            with self.assertRaises(TelemetryParseError) as ctx:
                parse_telemetry_file(big, self.bundle)
            self.assertEqual(ctx.exception.reason_code, "input_too_large")

    def test_auto_detection_covers_all_three_formats(self) -> None:
        rack = ROOT / "fixtures" / "rack"
        t1 = parse_telemetry_file(rack / "port-01-healthy-800g-dr8.txt", self.bundle)
        t2 = parse_telemetry_file(rack / "port-04-prefec-ber-cliff-kp4.txt", self.bundle)
        t3 = parse_telemetry_file(rack / "port-06-eos-multilane-crc-flaps.txt", self.bundle)
        self.assertEqual(t1.parser_format, "ethtool")
        self.assertEqual(t2.parser_format, "mlxlink")
        self.assertEqual(t3.parser_format, "eos")

    def test_rejects_negative_bias_across_parsers(self) -> None:
        eth = """
# profile: 400G-DR4
Module temperature : 40.0 degrees C
Module voltage : 3.30 V
Laser bias current (Channel 1) : -1.0 mA
Laser bias current (Channel 2) : 50.0 mA
Laser bias current (Channel 3) : 50.0 mA
Laser bias current (Channel 4) : 50.0 mA
Laser output power (Channel 1) : 0.2 dBm
Laser output power (Channel 2) : 0.2 dBm
Laser output power (Channel 3) : 0.2 dBm
Laser output power (Channel 4) : 0.2 dBm
Receiver signal average optical power (Channel 1) : -1.5 dBm
Receiver signal average optical power (Channel 2) : -1.5 dBm
Receiver signal average optical power (Channel 3) : -1.5 dBm
Receiver signal average optical power (Channel 4) : -1.5 dBm
"""
        with self.assertRaises(TelemetryParseError) as ctx:
            parse_telemetry_text(eth, self.bundle, link_id="neg-bias")
        self.assertEqual(ctx.exception.reason_code, "invalid_bias")

    def test_rejects_underflowing_raw_ber(self) -> None:
        mlx = """
# profile: 400G-DR4
State : Active
Temperature [C] : 40.0
Voltage [V] : 3.30
TX Bias Current [mA] : 50, 50, 50, 50
TX Power [dBm] : 0.2, 0.2, 0.2, 0.2
RX Power [dBm] : -1.5, -1.5, -1.5, -1.5
Raw Physical BER : 1e-400
"""
        with self.assertRaises(TelemetryParseError) as ctx:
            parse_telemetry_text(mlx, self.bundle, link_id="underflow")
        self.assertEqual(ctx.exception.reason_code, "ber_underflow")

    def test_partial_ethtool_threshold_override_emits_warning(self) -> None:
        text = """
# profile: 400G-DR4
Module temperature : 40.0 degrees C
Module voltage : 3.30 V
Module temperature high alarm threshold : 80.0 degrees C
Laser bias current (Channel 1) : 50.0 mA
Laser bias current (Channel 2) : 50.0 mA
Laser bias current (Channel 3) : 50.0 mA
Laser bias current (Channel 4) : 50.0 mA
Laser output power (Channel 1) : 0.2 dBm
Laser output power (Channel 2) : 0.2 dBm
Laser output power (Channel 3) : 0.2 dBm
Laser output power (Channel 4) : 0.2 dBm
Receiver signal average optical power (Channel 1) : -1.5 dBm
Receiver signal average optical power (Channel 2) : -1.5 dBm
Receiver signal average optical power (Channel 3) : -1.5 dBm
Receiver signal average optical power (Channel 4) : -1.5 dBm
"""
        tel = parse_telemetry_text(text, self.bundle, link_id="partial-ov")
        self.assertIsNone(tel.overrides)
        self.assertTrue(
            any(w.startswith("incomplete_threshold_override:temp_c") for w in tel.parse_warnings)
        )

    def test_eos_multiport_matching_and_corrupt_counter_rejection(self) -> None:
        multi_ok = """
# profile: 400G-DR4
show interfaces transceiver dom
Et1/2/1
  Temperature: 40.0 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   52.0      0.20           -1.50
  2   52.0      0.20           -1.50
  3   52.0      0.20           -1.50
  4   52.0      0.20           -1.50

show interfaces counters errors
Port           FCS   Align  Symbol  Rx  Tx  Flaps
Ethernet1/1/1  999   0      0       0   0   5
Ethernet1/2/1  12    0      3       12  0   0
"""
        tel = parse_telemetry_text(multi_ok, self.bundle, link_id="eos-multi")
        self.assertEqual(tel.fec.fcs_errors, 12)
        self.assertEqual(tel.fec.symbol_errors, 3)
        self.assertEqual(tel.fec.flap_count, 0)

        multi_miss = multi_ok.replace("Ethernet1/2/1  12", "Ethernet1/3/1  12")
        with self.assertRaises(TelemetryParseError) as ctx_miss:
            parse_telemetry_text(multi_miss, self.bundle, link_id="eos-miss")
        self.assertEqual(ctx_miss.exception.reason_code, "port_mismatch")

        bad_tok = multi_ok.replace("Ethernet1/2/1  12", "Ethernet1/2/1  BAD")
        with self.assertRaises(TelemetryParseError) as ctx_bad:
            parse_telemetry_text(bad_tok, self.bundle, link_id="eos-bad")
        self.assertEqual(ctx_bad.exception.reason_code, "invalid_integer")

    def test_baseline_invalid_utf8_raises_parse_error(self) -> None:
        capture = """
# profile: 400G-DR4
Et1/1/1
  Temperature: 40.5 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   52.0      0.20           -1.50
  2   52.0      0.20           -1.50
  3   52.0      0.20           -1.50
  4   52.0      0.20           -1.50
"""
        with tempfile.TemporaryDirectory() as tmp:
            cap_path = Path(tmp) / "eos.txt"
            base_path = Path(tmp) / "base.bin"
            cap_path.write_text(capture, encoding="utf-8")
            base_path.write_bytes(b"\xff\xfe\x00\x01")
            with self.assertRaises(TelemetryParseError) as ctx:
                parse_telemetry_file(cap_path, self.bundle, baseline_path=base_path)
            self.assertEqual(ctx.exception.reason_code, "baseline_invalid_encoding")


if __name__ == "__main__":
    unittest.main()
