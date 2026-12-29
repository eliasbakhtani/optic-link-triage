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
    _normalize_console_capture,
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

    def test_switch_ber_prbs31_glued_sync_loss_and_multiple_sfp_passes(self) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-prbs31-glued-sync-loss.txt"
        tel = parse_telemetry_file(fixture, self.bundle)
        self.assertEqual(tel.parser_format, "switch_ber")
        self.assertEqual(tel.profile_name, "800G-DR8")
        self.assertEqual(tel.media_type, "OPTICAL")
        self.assertFalse(tel.has_dom)
        self.assertEqual(tel.lanes, ())
        self.assertEqual(tel.module_serial, "SN-PRBS-800G-0027")
        self.assertAlmostEqual(tel.temperature_c or 0.0, 44.2, places=3)
        self.assertIsNone(tel.voltage_v)
        self.assertIn("multiple_sfp_passes_used_last", tel.parse_warnings)
        self.assertNotIn("missing_or_invalid_module_serial", tel.parse_warnings)
        self.assertEqual(len(tel.fec.per_lane_pre_fec_ber), 8)
        self.assertIsNone(tel.fec.per_lane_pre_fec_ber[0])
        self.assertEqual(tel.fec.sync_lost_lanes, (1,))
        self.assertAlmostEqual(tel.fec.raw_pre_fec_ber or 0.0, 2.3e-8, places=12)

    def test_switch_ber_fpp_dac_and_invalid_serial_handling(self) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-fpp-400g-cr8-high-ber.txt"
        tel = parse_telemetry_file(fixture, self.bundle)
        self.assertEqual(tel.parser_format, "switch_ber")
        self.assertEqual(tel.profile_name, "800G-DR8")
        self.assertEqual(tel.media_type, "DAC")
        self.assertFalse(tel.has_dom)
        self.assertIsNone(tel.temperature_c)
        self.assertIsNone(tel.voltage_v)
        self.assertEqual(tel.module_serial, "SN-DAC-400G-0019")
        self.assertEqual(tel.fec.fec_type, "RS544-2xN")
        self.assertEqual(tel.fec.sync_lost_lanes, ())
        self.assertAlmostEqual(tel.fec.raw_pre_fec_ber or 0.0, 3.2e-4, places=10)

        glued_invalid_sn = (
            "fpp2( 10)  up  4  400G  400G-CR4  RS544\r\n"
            "Vendor: Generic  Serial Number: Not Present  Port 2: Copper"
            "--------fpp2[0] : 1.0e-9fpp2[1] : 2.0e-9 fpp2[2] : 3.0e-9fpp2[3] : 4.0e-9"
        )
        norm = _normalize_console_capture(glued_invalid_sn)
        self.assertIn("\nfpp2[1] : 2.0e-9", norm)
        tel2 = parse_telemetry_text(glued_invalid_sn, self.bundle, link_id="fpp2-glued")
        self.assertEqual(tel2.profile_name, "400G-DR4")
        self.assertIsNone(tel2.module_serial)
        self.assertIn("missing_or_invalid_module_serial", tel2.parse_warnings)
        self.assertEqual(len(tel2.fec.per_lane_pre_fec_ber), 4)

    def test_mlxlink_raw_ber_floor_sentinel_and_secondary_pf_no_dom(self) -> None:
        raw_sentinel = """
# profile: 400G-DR4
State                          : Active
Width                          : 4x
Module Serial Number           : SN-DUAL-PF-01
PF Index                       : 0
Temperature [C]                : 41.0
Voltage [mV]                   : 3300.0
TX Bias Current [mA]           : 50.0, 50.1, 49.9, 50.2
TX Power [dBm]                 : 0.2, 0.3, 0.1, 0.2
RX Power [dBm]                 : -1.5, -1.6, -1.4, -1.5
Raw Physical BER               : 15E-255
Effective Physical BER         : 15E-255
Effective Physical Errors      : 0
"""
        tel0 = parse_telemetry_text(raw_sentinel, self.bundle, link_id="pf0")
        self.assertIsNone(tel0.fec.raw_pre_fec_ber)
        self.assertEqual(tel0.fec.effective_ber, 0.0)
        self.assertEqual(tel0.module_serial, "SN-DUAL-PF-01")
        self.assertEqual(tel0.pf_index, 0)
        self.assertTrue(tel0.has_dom)
        self.assertIn("raw_ber_floor_sentinel_excluded", tel0.parse_warnings)

        pf1_no_dom = """
# profile: 400G-DR4
State                          : Active
Module Serial Number           : SN-DUAL-PF-01
PF Index                       : 1
Raw Physical BER               : 2.5E-7
Effective Physical BER         : 15E-255
Effective Physical Errors      : 0
"""
        tel1 = parse_telemetry_text(pf1_no_dom, self.bundle, link_id="pf1")
        self.assertEqual(tel1.pf_index, 1)
        self.assertEqual(tel1.module_serial, "SN-DUAL-PF-01")
        self.assertFalse(tel1.has_dom)
        self.assertEqual(tel1.lanes, ())
        self.assertIsNone(tel1.temperature_c)
        self.assertIsNone(tel1.voltage_v)

    def test_baseline_thermal_and_bias_drift_warnings(self) -> None:
        capture = """
# profile: 400G-DR4
Et1/1/1
  Temperature: 52.0 C
  Voltage: 3.30 V
  Ch  Bias(mA)  TX Power(dBm)  RX Power(dBm)
  1   64.5      0.20           -1.50
  2   52.2      0.10           -1.60
  3   51.9      0.30           -1.40
  4   52.1      0.20           -1.55
"""
        with tempfile.TemporaryDirectory() as tmp:
            cap_path = Path(tmp) / "eos.txt"
            base_path = Path(tmp) / "cold_base.json"
            cap_path.write_text(capture, encoding="utf-8")
            base_path.write_text(
                json.dumps(
                    {
                        "temperature_c": 32.0,
                        "lane_bias_ma": [50.0, 50.0, 50.0, 50.0],
                    }
                ),
                encoding="utf-8",
            )
            tel = parse_telemetry_file(cap_path, self.bundle, baseline_path=base_path)
            self.assertAlmostEqual(tel.thermal_drift_c_delta or 0.0, 20.0, places=4)
            self.assertAlmostEqual(tel.max_bias_delta_ma or 0.0, 14.5, places=4)
            self.assertIn("high_thermal_delta_from_cold_baseline", tel.parse_warnings)
            self.assertIn("high_bias_drift_from_cold_baseline", tel.parse_warnings)

    def test_switch_ber_multisample_timestamp_spike_and_per_lane_worst(self) -> None:
        fixture = ROOT / "fixtures" / "switch_ber" / "port-multisample-marginal-spike.txt"
        tel = parse_telemetry_file(fixture, self.bundle)
        self.assertEqual(tel.parser_format, "switch_ber")
        self.assertEqual(tel.profile_name, "800G-DR8")
        self.assertEqual(tel.module_serial, "SN-OPT-800G-0012")
        self.assertIsNone(tel.eeprom_read_error)
        self.assertEqual(tel.fec.ber_sample_count, 6)
        self.assertEqual(tel.fec.peak_sample_index, 3)
        self.assertAlmostEqual(tel.fec.raw_pre_fec_ber or 0.0, 5.05e-5, places=10)
        self.assertAlmostEqual(tel.fec.latest_pre_fec_ber or 0.0, 1.96e-5, places=10)
        self.assertEqual(len(tel.fec.sample_worst_bers), 6)
        self.assertAlmostEqual(tel.fec.sample_worst_bers[0] or 0.0, 8.40e-6, places=10)
        self.assertAlmostEqual(tel.fec.sample_worst_bers[2] or 0.0, 5.05e-5, places=10)
        self.assertAlmostEqual(tel.fec.sample_worst_bers[5] or 0.0, 1.96e-5, places=10)
        self.assertEqual(len(tel.fec.per_lane_pre_fec_ber), 8)
        self.assertAlmostEqual(tel.fec.per_lane_pre_fec_ber[4] or 0.0, 5.05e-5, places=10)

    def test_switch_ber_multisample_sample_header_and_separator_boundaries(self) -> None:
        with_headers = """
# profile: 400G-DR4
=== Sample 1 ===
fpp4[0] : 1.0e-8
fpp4[1] : 1.2e-8
fpp4[2] : 1.1e-8
fpp4[3] : 1.3e-8
Sample 2
fpp4[0] : 4.2e-5
fpp4[1] : 1.2e-8
fpp4[2] : 1.1e-8
fpp4[3] : 1.3e-8
========
fpp4[0] : 8.0e-6
fpp4[1] : 1.1e-8
fpp4[2] : 1.0e-8
fpp4[3] : 1.2e-8
"""
        tel = parse_telemetry_text(with_headers, self.bundle, link_id="multi-hdr")
        self.assertEqual(tel.fec.ber_sample_count, 3)
        self.assertEqual(tel.fec.peak_sample_index, 2)
        self.assertAlmostEqual(tel.fec.raw_pre_fec_ber or 0.0, 4.2e-5, places=10)
        self.assertAlmostEqual(tel.fec.latest_pre_fec_ber or 0.0, 8.0e-6, places=10)

    def test_switch_ber_duplicate_lane_within_same_sample_still_rejected(self) -> None:
        dup_fpp = """
# profile: 400G-DR4
2026-12-08 14:01:00 ====
fpp4[0] : 1.0e-8
fpp4[1] : 1.2e-8
fpp4[1] : 1.3e-8
fpp4[2] : 1.1e-8
fpp4[3] : 1.4e-8
"""
        with self.assertRaises(TelemetryParseError) as ctx:
            parse_telemetry_text(dup_fpp, self.bundle, link_id="dup-fpp")
        self.assertEqual(ctx.exception.reason_code, "duplicate_lane")

        dup_no_boundary = """
# profile: 400G-DR4
fpp4[0] : 1.0e-8
fpp4[1] : 1.2e-8
fpp4[0] : 1.5e-8
"""
        with self.assertRaises(TelemetryParseError) as ctx2:
            parse_telemetry_text(dup_no_boundary, self.bundle, link_id="dup-nobound")
        self.assertEqual(ctx2.exception.reason_code, "duplicate_lane")

    def test_switch_ber_eeprom_read_error_ret7_and_dash_serial(self) -> None:
        ret7_log = """
# profile: 400G-DR4
fpp8( 8)  up  4  400G  400G-DR4  RS544
Port 8:
  Failed to read vendor_part_num, ret=7
  Vendor Name       : -
  Vendor Part Num   : -
  Vendor Serial Num : -
fpp8[0] : 1.2e-8
fpp8[1] : 2.5e-5
fpp8[2] : 1.4e-8
fpp8[3] : 1.1e-8
"""
        tel = parse_telemetry_text(ret7_log, self.bundle, link_id="ret7-test")
        self.assertEqual(tel.eeprom_read_error, "ret=7")
        self.assertIsNone(tel.module_serial)
        self.assertIn("eeprom_read_error", tel.parse_warnings)
        self.assertIn("missing_or_invalid_module_serial", tel.parse_warnings)

        alt_err = ret7_log.replace(
            "Failed to read vendor_part_num, ret=7",
            "eeprom read failed on port 8, ret=12",
        )
        tel2 = parse_telemetry_text(alt_err, self.bundle, link_id="ret12-test")
        self.assertEqual(tel2.eeprom_read_error, "ret=12")
        self.assertIn("eeprom_read_error", tel2.parse_warnings)

    def test_switch_ber_ret7_in_earlier_sfp_pass_ignored_when_final_pass_succeeds(self) -> None:
        text = """
# profile: 400G-DR4
SFP test all
Port 6:
  Failed to read vendor_part_num, ret=7
  Vendor Serial Num : -
SFP test all
Port 6:
  Vendor Name       : GenericOptics
  Vendor Part Num   : QSFP-DD-400G-DR4
  Vendor Serial Num : SN-OPT-400G-0006
  Temperature       : 41.5 C
fpp6[0] : 1.0e-8
fpp6[1] : 1.1e-8
fpp6[2] : 1.2e-8
fpp6[3] : 1.3e-8
"""
        tel = parse_telemetry_text(text, self.bundle, link_id="sfp-retry")
        self.assertIsNone(tel.eeprom_read_error)
        self.assertEqual(tel.module_serial, "SN-OPT-400G-0006")
        self.assertIn("multiple_sfp_passes_used_last", tel.parse_warnings)
        self.assertNotIn("eeprom_read_error", tel.parse_warnings)


if __name__ == "__main__":
    unittest.main()
