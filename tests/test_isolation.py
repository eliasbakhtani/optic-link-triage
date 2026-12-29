"""Tests for the physical A/B swap-isolation RMA gating state machine."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from optic_link_triage.isolation import IsolationCaseError, evaluate_isolation_case
from optic_link_triage.profiles import load_profiles

ROOT = Path(__file__).resolve().parents[1]
ISO_DIR = ROOT / "fixtures" / "isolation"


class IsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_profiles(ROOT / "profiles.toml")

    def _eval_inline(self, doc: dict) -> object:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "case.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            return evaluate_isolation_case(path, self.bundle)

    def test_bundled_isolation_fixtures(self) -> None:
        v_rma = evaluate_isolation_case(ISO_DIR / "case-module-follows-rma.json", self.bundle)
        self.assertEqual(v_rma.verdict, "FAULT_FOLLOWED_MODULE_RMA_OPTIC")
        self.assertTrue(v_rma.rma_recommended)
        self.assertEqual(v_rma.exit_code, 10)
        self.assertEqual(len(v_rma.stages), 5)

        v_port = evaluate_isolation_case(ISO_DIR / "case-port-stays-no-rma.json", self.bundle)
        self.assertEqual(v_port.verdict, "FAULT_STAYED_ON_PORT_OR_TRUNK")
        self.assertFalse(v_port.rma_recommended)
        self.assertEqual(v_port.exit_code, 10)
        self.assertIn("Do NOT RMA", v_port.next_physical_step)

        v_inc = evaluate_isolation_case(
            ISO_DIR / "case-incomplete-needs-control.json", self.bundle
        )
        self.assertEqual(v_inc.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertFalse(v_inc.rma_recommended)
        self.assertEqual(v_inc.exit_code, 20)
        self.assertIn("control", v_inc.next_physical_step.lower())

    def test_cleared_by_cleaning_or_reseat_and_requires_documented_step(self) -> None:
        opt_cleaned = {
            "case_id": "opt-clean",
            "media_type": "OPTICAL",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                },
                "t1": {
                    "status": "PASS",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                    "cleaned": True,
                },
            },
        }
        v_opt = self._eval_inline(opt_cleaned)
        self.assertEqual(v_opt.verdict, "CLEARED_BY_CLEANING_OR_RESEAT")
        self.assertFalse(v_opt.rma_recommended)
        self.assertEqual(v_opt.exit_code, 0)

        dac_reseated = {
            "case_id": "dac-reseat",
            "media_type": "DAC",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-DAC",
                    "port": "Et1/2",
                    "load_state": "traffic_hot",
                },
                "t1": {
                    "status": "PASS",
                    "module_sn": "SN-DAC",
                    "port": "Et1/2",
                    "load_state": "traffic_hot",
                    "reseated": True,
                },
            },
        }
        v_dac = self._eval_inline(dac_reseated)
        self.assertEqual(v_dac.verdict, "CLEARED_BY_CLEANING_OR_RESEAT")
        self.assertEqual(v_dac.exit_code, 0)

        opt_uncleaned = {
            "case_id": "opt-no-clean",
            "media_type": "OPTICAL",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                },
                "t1": {
                    "status": "PASS",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                    "reseated": True,
                },
            },
        }
        v_unclean = self._eval_inline(opt_uncleaned)
        self.assertEqual(v_unclean.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v_unclean.exit_code, 20)

    def test_cold_idle_never_qualifies_passing_retest_or_control(self) -> None:
        cold_t1 = {
            "case_id": "cold-t1",
            "media_type": "OPTICAL",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "traffic_hot",
                },
                "t1": {
                    "status": "PASS",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "cold_idle",
                    "cleaned": True,
                },
            },
        }
        v1 = self._eval_inline(cold_t1)
        self.assertEqual(v1.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v1.exit_code, 20)
        self.assertIn("cold_idle", " ".join(v1.reasons))

        cold_ctrl = {
            "case_id": "cold-ctrl",
            "media_type": "OPTICAL",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                },
                "t1": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "prbs_soak",
                    "cleaned": True,
                },
                "control": {
                    "status": "PASS",
                    "module_sn": "SN-Y",
                    "port": "Et1/2",
                    "load_state": "cold_idle",
                },
            },
        }
        v2 = self._eval_inline(cold_ctrl)
        self.assertEqual(v2.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v2.exit_code, 20)
        self.assertIn("cold_idle", " ".join(v2.reasons))

    def test_load_mismatch_role_mismatch_and_ambiguous_swap_fail_closed(self) -> None:
        base = {
            "case_id": "swap-base",
            "media_type": "OPTICAL",
            "stages": {
                "t0": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "traffic_hot",
                },
                "t1": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/1",
                    "load_state": "traffic_hot",
                    "cleaned": True,
                },
                "control": {
                    "status": "PASS",
                    "module_sn": "SN-Y",
                    "port": "Et1/2",
                    "load_state": "traffic_hot",
                },
                "t2a": {
                    "status": "PASS",
                    "module_sn": "SN-Y",
                    "port": "Et1/1",
                    "load_state": "traffic_hot",
                },
                "t2b": {
                    "status": "FAIL",
                    "module_sn": "SN-X",
                    "port": "Et1/2",
                    "load_state": "traffic_hot",
                },
            },
        }

        # Load state mismatch on t2b.
        mismatch_load = json.loads(json.dumps(base))
        mismatch_load["stages"]["t2b"]["load_state"] = "prbs_soak"
        v_load = self._eval_inline(mismatch_load)
        self.assertEqual(v_load.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v_load.exit_code, 20)

        # Role mismatch (wrong module SN in t2a).
        mismatch_sn = json.loads(json.dumps(base))
        mismatch_sn["stages"]["t2a"]["module_sn"] = "SN-Z"
        v_sn = self._eval_inline(mismatch_sn)
        self.assertEqual(v_sn.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v_sn.exit_code, 20)

        # Both t2a and t2b FAIL -> dual fault indeterminate.
        both_fail = json.loads(json.dumps(base))
        both_fail["stages"]["t2a"]["status"] = "FAIL"
        v_bf = self._eval_inline(both_fail)
        self.assertEqual(v_bf.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v_bf.exit_code, 20)

        # Both t2a and t2b PASS -> intermittent/reseat indeterminate.
        both_pass = json.loads(json.dumps(base))
        both_pass["stages"]["t2b"]["status"] = "PASS"
        v_bp = self._eval_inline(both_pass)
        self.assertEqual(v_bp.verdict, "INDETERMINATE_NEEDS_PHYSICAL_STEP")
        self.assertEqual(v_bp.exit_code, 20)

    def test_invalid_json_raises_isolation_case_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(IsolationCaseError):
                evaluate_isolation_case(bad, self.bundle)


if __name__ == "__main__":
    unittest.main()
