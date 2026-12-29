"""CLI integration tests verifying subcommands, formats, and exit codes."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from optic_link_triage.cli import main

ROOT = Path(__file__).resolve().parents[1]
RACK = ROOT / "fixtures" / "rack"


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = main(args)
    return rc, out.getvalue(), err.getvalue()


class CLITests(unittest.TestCase):
    def test_validate_profiles_ok_and_invalid(self) -> None:
        rc, out, _ = _run_cli(["validate-profiles"])
        self.assertEqual(rc, 0)
        self.assertIn("OK schema_version=1", out)
        self.assertIn("sha256=", out)

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.toml"
            bad.write_text("schema_version = 99\n", encoding="utf-8")
            rc_bad, _, err_bad = _run_cli(["validate-profiles", "--profiles", str(bad)])
            self.assertEqual(rc_bad, 2)
            self.assertIn("error:", err_bad)

    def test_analyze_exit_codes_0_10_20_2(self) -> None:
        rc0, out0, _ = _run_cli(
            ["analyze", str(RACK / "port-01-healthy-800g-dr8.txt"), "--format", "json"]
        )
        self.assertEqual(rc0, 0)
        data0 = json.loads(out0)
        self.assertEqual(data0["status"], "PASS")

        rc10, out10, _ = _run_cli(
            ["analyze", str(RACK / "port-02-dirty-mpo-lane3-skew.txt"), "--format", "table"]
        )
        self.assertEqual(rc10, 10)
        self.assertIn("CLEAN_OR_REPLACE_MPO_PATCH_LANE", out10)

        rc20, out20, _ = _run_cli(
            ["analyze", str(RACK / "port-09-corrupt-eeprom.txt"), "--format", "json"]
        )
        self.assertEqual(rc20, 20)
        self.assertEqual(json.loads(out20)["action"], "ESCALATE_INCOMPLETE_TELEMETRY")

        rc2, _, err2 = _run_cli(["analyze", str(RACK / "does-not-exist.txt")])
        self.assertEqual(rc2, 2)
        self.assertIn("error:", err2)

    def test_demo_and_queue_formats(self) -> None:
        rc_tbl, out_tbl, _ = _run_cli(["demo", "--format", "table"])
        self.assertEqual(rc_tbl, 20)
        self.assertIn("optic-link-triage rack queue", out_tbl)
        self.assertIn("ports=9", out_tbl)
        self.assertIn("71.25", out_tbl)

        rc_json, out_json, _ = _run_cli(["demo", "--format", "json"])
        self.assertEqual(rc_json, 20)
        payload = json.loads(out_json)
        self.assertEqual(payload["total_ports"], 9)
        self.assertEqual(len(payload["verdicts"]), 9)
        self.assertIn("parse_warnings", payload["verdicts"][0])

        rc_csv, out_csv, _ = _run_cli(["queue", str(RACK), "--format", "csv"])
        self.assertEqual(rc_csv, 20)
        rows = list(csv.DictReader(io.StringIO(out_csv)))
        self.assertEqual(len(rows), 9)
        self.assertEqual(rows[0]["rank"], "1")
        self.assertIn("parse_warnings", rows[0])

    def test_analyze_switch_ber_and_isolate_subcommand(self) -> None:
        sw_dir = ROOT / "fixtures" / "switch_ber"
        rc_prbs, out_prbs, _ = _run_cli(
            [
                "analyze",
                str(sw_dir / "port-prbs31-glued-sync-loss.txt"),
                "--parser",
                "switch_ber",
                "--format",
                "json",
            ]
        )
        self.assertEqual(rc_prbs, 10)
        prbs_data = json.loads(out_prbs)
        self.assertEqual(prbs_data["parser_format"], "switch_ber")
        self.assertEqual(prbs_data["action"], "ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS")
        self.assertIn("multiple_sfp_passes_used_last", prbs_data["parse_warnings"])

        rc_fpp, out_fpp, _ = _run_cli(
            ["analyze", str(sw_dir / "port-fpp-400g-cr8-high-ber.txt"), "--format", "table"]
        )
        self.assertEqual(rc_fpp, 10)
        self.assertIn("ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS", out_fpp)

        iso_dir = ROOT / "fixtures" / "isolation"
        rc_rma, out_rma, _ = _run_cli(
            ["isolate", str(iso_dir / "case-module-follows-rma.json"), "--format", "json"]
        )
        self.assertEqual(rc_rma, 10)
        rma_data = json.loads(out_rma)
        self.assertEqual(rma_data["verdict"], "FAULT_FOLLOWED_MODULE_RMA_OPTIC")
        self.assertTrue(rma_data["rma_recommended"])

        rc_port, out_port, _ = _run_cli(
            ["isolate", str(iso_dir / "case-port-stays-no-rma.json"), "--format", "table"]
        )
        self.assertEqual(rc_port, 10)
        self.assertIn("FAULT_STAYED_ON_PORT_OR_TRUNK", out_port)

        rc_inc, out_inc, _ = _run_cli(
            ["isolate", str(iso_dir / "case-incomplete-needs-control.json"), "--format", "table"]
        )
        self.assertEqual(rc_inc, 20)
        self.assertIn("INDETERMINATE_NEEDS_PHYSICAL_STEP", out_inc)

        rc_miss, _, err_miss = _run_cli(["isolate", str(iso_dir / "missing.json")])
        self.assertEqual(rc_miss, 2)
        self.assertIn("error:", err_miss)


if __name__ == "__main__":
    unittest.main()
