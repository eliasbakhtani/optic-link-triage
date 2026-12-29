"""Tests for multi-port switch console transcript parsing, extraction, and EEPROM fallback."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from optic_link_triage.profiles import load_profiles
from optic_link_triage.report import format_transcript_report, transcript_report_to_dict
from optic_link_triage.transcript import (
    TranscriptError,
    extract_port_telemetry,
    parse_switch_transcript,
    triage_switch_transcript,
)

ROOT = Path(__file__).resolve().parents[1]
MULTIPORT_FIXTURE = ROOT / "fixtures" / "switch_ber" / "switch-raw-multiport-ret7.txt"


class TranscriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_profiles(ROOT / "profiles.toml")

    def test_parse_multiport_transcript_uses_final_sfp_pass_and_tracks_samples(self) -> None:
        raw_text = MULTIPORT_FIXTURE.read_text(encoding="utf-8")
        transcript = parse_switch_transcript(raw_text)

        self.assertEqual(transcript.unit_id, "U04")
        self.assertEqual(transcript.sfp_pass_count, 2)
        self.assertEqual(transcript.total_ber_samples, 4)
        self.assertIn("multiple_sfp_passes_used_last", transcript.warnings)
        self.assertEqual(sorted(transcript.ports.keys()), [11, 12, 13, 24])

        p12 = transcript.ports[12]
        self.assertEqual(p12.port_name, "fpp12")
        self.assertIsNone(p12.module_serial)
        self.assertEqual(p12.eeprom_read_error, "ret=7")
        self.assertFalse(p12.eeprom_readable)
        self.assertEqual(p12.ber_sample_count, 4)
        self.assertEqual(p12.peak_sample_index, 2)
        self.assertAlmostEqual(p12.peak_ber or 0.0, 1.85e-4, places=10)
        self.assertAlmostEqual(p12.latest_ber or 0.0, 4.20e-5, places=10)

        # Port 24 had N/A in pass 1 and SN-OPT-800G-0024 in final pass 2.
        p24 = transcript.ports[24]
        self.assertEqual(p24.module_serial, "SN-OPT-800G-0024")
        self.assertTrue(p24.eeprom_readable)
        self.assertAlmostEqual(p24.temperature_c or 0.0, 44.6, places=2)
        self.assertEqual(p24.peak_sample_index, 3)
        self.assertAlmostEqual(p24.peak_ber or 0.0, 6.40e-5, places=10)

    def test_extract_port_with_neighbor_context_p_minus_1_p_p_plus_1(self) -> None:
        raw_text = MULTIPORT_FIXTURE.read_text(encoding="utf-8")
        transcript = parse_switch_transcript(raw_text)

        res = extract_port_telemetry(transcript, 12, self.bundle, neighbor_context=True)
        self.assertEqual(res.unit_id, "U04")
        self.assertEqual(res.port_num, 12)
        self.assertEqual(res.verdict.status, "CRITICAL")
        self.assertEqual(res.verdict.exit_code, 10)
        self.assertIsNotNone(res.telemetry)
        assert res.telemetry is not None
        self.assertEqual(res.telemetry.eeprom_read_error, "ret=7")
        self.assertEqual(res.telemetry.fec.ber_sample_count, 4)
        self.assertEqual(res.telemetry.fec.peak_sample_index, 2)

        ann = dict(res.verdict.annotations)
        self.assertEqual(ann.get("ber_transient_spike"), True)
        self.assertEqual(ann.get("eeprom_read_error"), "ret=7")
        self.assertEqual([n.port_num for n in res.neighbor_eeprom], [11, 12, 13])
        self.assertEqual(res.neighbor_eeprom[0].module_serial, "SN-OPT-800G-0011")
        self.assertIsNone(res.neighbor_eeprom[1].module_serial)
        self.assertEqual(res.neighbor_eeprom[2].module_serial, "SN-OPT-800G-0013")

    def test_triage_transcript_serial_match_uses_final_sfp_pass(self) -> None:
        report = triage_switch_transcript(
            MULTIPORT_FIXTURE,
            self.bundle,
            serial="SN-OPT-800G-0024",
        )
        self.assertEqual(report.mode, "serial")
        self.assertEqual(report.exit_code, 10)
        self.assertEqual(len(report.results), 1)
        self.assertEqual(report.unreadable_fallbacks, ())
        res = report.results[0]
        self.assertEqual(res.port_num, 24)
        self.assertEqual(res.verdict.status, "WARN")
        self.assertEqual(dict(res.verdict.annotations).get("ber_transient_spike"), True)

    def test_triage_transcript_serial_miss_returns_unreadable_eeprom_fallback(self) -> None:
        report = triage_switch_transcript(
            MULTIPORT_FIXTURE,
            self.bundle,
            serial="UNKNOWN123",
            neighbor_context=True,
        )
        self.assertEqual(report.mode, "serial_fallback")
        self.assertEqual(report.exit_code, 20)
        self.assertEqual(report.results, ())
        self.assertEqual(len(report.unreadable_fallbacks), 1)

        fb = report.unreadable_fallbacks[0]
        self.assertEqual(fb.unit_id, "U04")
        self.assertEqual(fb.port_num, 12)
        self.assertEqual(fb.port_name, "fpp12")
        self.assertEqual(fb.status, "CRITICAL")
        self.assertAlmostEqual(fb.peak_ber or 0.0, 1.85e-4, places=10)
        self.assertEqual(fb.peak_sample_index, 2)
        self.assertEqual(fb.ber_sample_count, 4)
        self.assertAlmostEqual(fb.latest_ber or 0.0, 4.20e-5, places=10)
        self.assertEqual(fb.eeprom_read_error, "ret=7")
        # Searched serial MUST NEVER be attached onto an unreadable EEPROM port.
        self.assertIsNone(fb.module_serial)
        self.assertEqual([n.port_num for n in fb.neighbor_eeprom], [11, 12, 13])

        payload = transcript_report_to_dict(report)
        self.assertIsNone(payload["unreadable_fallbacks"][0]["module_serial"])
        table_txt = format_transcript_report(report, "table")
        self.assertIn("fpp12", table_txt)
        self.assertIn("ret=7", table_txt)
        self.assertIn("NOT attached", table_txt)

    def test_triage_transcript_serial_miss_with_no_unreadable_failing_ports(self) -> None:
        healthy_text = """
# unit_id: U09
fpp1( 1)  up  4  400G  400G-DR4  RS544
SFP test all
Port 1:
  Vendor Name       : GenericOptics
  Vendor Part Num   : QSFP-DD-400G-DR4
  Vendor Serial Num : SN-OK-0001
  Temperature       : 39.0 C
2026-12-08 16:00:00 ====
fpp1[0] : 1.0e-8
fpp1[1] : 1.1e-8
fpp1[2] : 1.2e-8
fpp1[3] : 1.0e-8
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ok.txt"
            p.write_text(healthy_text, encoding="utf-8")
            report = triage_switch_transcript(p, self.bundle, serial="NOT-THERE")
            self.assertEqual(report.mode, "serial_fallback")
            self.assertEqual(report.exit_code, 20)
            self.assertEqual(report.unreadable_fallbacks, ())
            self.assertTrue(any("no failing/marginal ports" in n for n in report.notes))

    def test_triage_transcript_all_failing_ranks_and_excludes_healthy_ports(self) -> None:
        report = triage_switch_transcript(
            MULTIPORT_FIXTURE,
            self.bundle,
            all_failing=True,
        )
        self.assertEqual(report.mode, "all_failing")
        self.assertEqual(report.exit_code, 10)
        self.assertEqual([r.port_num for r in report.results], [12, 24])
        self.assertEqual(report.results[0].verdict.status, "CRITICAL")
        self.assertEqual(report.results[1].verdict.status, "WARN")

    def test_triage_transcript_unit_override_and_prbs_rows(self) -> None:
        prbs_transcript = (
            "SFP test all\n"
            "Port 5: Vendor: GenericOptics  Part Number: OSFP-800G-DR8  "
            "Serial Number: N/A  Medium Type: Optical  Temp: 43.0 C\n"
            "----------------------------------------------------------------------------------\n"
            "| Port : Lane : SerDes : Gen : Pattern : ErrCnt : Sync Status : BER : Result |\n"
            "----------------------------------------------------------------------------------\n"
            "| 5 : 0 : ISG11 : 5 : PRBS31 : 0 : LINK_DOWN : 0.0 : FAIL |\n"
            "| 5 : 1 : ISG11 : 5 : PRBS31 : 0 : LOCKED : 1.1e-8 : PASS |\n"
            "| 5 : 2 : ISG11 : 5 : PRBS31 : 0 : LOCKED : 1.2e-8 : PASS |\n"
            "| 5 : 3 : ISG11 : 5 : PRBS31 : 0 : LOCKED : 1.3e-8 : PASS |\n"
            "----------------------------------------------------------------------------------\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "prbs.txt"
            p.write_text(prbs_transcript, encoding="utf-8")
            report = triage_switch_transcript(p, self.bundle, unit_id="U12", serial="MISSING-SN")
            self.assertEqual(report.unit_id, "U12")
            self.assertEqual(report.mode, "serial_fallback")
            self.assertEqual(len(report.unreadable_fallbacks), 1)
            fb = report.unreadable_fallbacks[0]
            self.assertEqual(fb.unit_id, "U12")
            self.assertEqual(fb.port_num, 5)
            self.assertEqual(fb.status, "CRITICAL")
            self.assertIsNone(fb.module_serial)

    def test_transcript_error_on_missing_port_or_empty_input(self) -> None:
        with self.assertRaises(TranscriptError):
            parse_switch_transcript("   \n  ")
        with self.assertRaises(TranscriptError):
            triage_switch_transcript(MULTIPORT_FIXTURE, self.bundle, port=99)


if __name__ == "__main__":
    unittest.main()
