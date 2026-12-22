import importlib.util
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from valuation import cli
from valuation import corporate_stages, workflow
from valuation.shared.io import PROJECT_ROOT, dump_json, find_run_in_output
from valuation.shared.state import new_state, save_state


class ResumeTests(unittest.TestCase):
    def test_resume_ignores_cached_empty_forecast(self):
        from valuation.forecast.financial.earnings import Card, forecast_lines

        history = {
            "gaps": [], "years": [2026, 2027, 2028], "annual_count": 3,
            "lines": [{"name": "公允价值变动收益", "kind": "收入", "actual": [18.46, 60.85, -81.60],
                       "comparables": [
                           {"period": "2025A", "value": -81.60, "source": "年报"},
                           {"period": "2025Q3", "value": -88.27, "source": "中期"},
                           {"period": "2026Q3", "value": 23.36, "source": "中期"},
                       ]}],
        }
        inputs = {"security": {"company": "招商银行", "sector": "bank", "ticker": "600036.SH"},
                  "valuation_date": "2026-12-18"}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            from valuation.shared.io import item_dir
            dump_json(item_dir(root, "公允价值变动收益") / "forecast.json", {
                "version": "old-gap",
                "card": Card(evidence=["2025A"], assumptions=[], gap="无法确定未来").model_dump(),
            })
            from pydantic_ai.models.test import TestModel
            model = TestModel(custom_output_args=dict(evidence=["2025A"], assumptions=[
                dict(year=y, method="金额", value=v, reason="以上年剩余期作为对照估计")
                for y, v in zip(history["years"], [31, 26, 20])]))
            cards = forecast_lines(inputs, history, {"events": [], "quantified_adjustments": []}, root, model=model)
            self.assertEqual(cards["lines"][0]["values"], [31, 26, 20])
            self.assertFalse(cards["gaps"])
            card_path = item_dir(root, "公允价值变动收益") / "forecast.json"
            before = card_path.read_bytes(), card_path.stat().st_mtime_ns
            with patch("valuation.forecast.financial.earnings._ask_model", side_effect=AssertionError("不能重跑已完成项")):
                resumed = forecast_lines(inputs, history, {"events": [], "quantified_adjustments": []}, root, model=model)
            self.assertEqual(resumed["lines"][0]["values"], [31, 26, 20])
            self.assertEqual(before, (card_path.read_bytes(), card_path.stat().st_mtime_ns))
            self.assertFalse((root / "drivers").exists())

    def test_old_run_rejected_before_lock_or_state_write(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dump_json(root / "run_state.json", {"run_id": "old", "ticker": "600036"})
            before = (root / "run_state.json").read_bytes()
            with self.assertRaises(SystemExit):
                cli.main(["--resume", str(root)])
            self.assertEqual(before, (root / "run_state.json").read_bytes())
            self.assertFalse((root / "logs").exists())

    def test_item_paths_are_contained_and_names_do_not_collide(self):
        from valuation.shared.io import item_dir
        with TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [item_dir(root, name) for name in ("../业务", "业务", "业务/甲", "业务／甲")]
            self.assertEqual(len(set(paths)), len(paths))
            self.assertTrue(all(path.resolve().is_relative_to(root.resolve()) for path in paths))
            self.assertTrue(item_dir(root, "总行").name.startswith("总行__"))
            self.assertTrue(item_dir(root, "营业成本").name.startswith("营业成本__"))

    def test_deliverable_paths_survive_moving_run_directory(self):
        from valuation.shared.io import relative_run_path, resolve_run_path
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            old = parent / "old"
            workbook = old / "deliverables" / "model.xlsx"
            workbook.parent.mkdir(parents=True)
            workbook.write_bytes(b"workbook")
            relative = relative_run_path(old, workbook)
            new = parent / "new"
            old.rename(new)
            self.assertEqual(resolve_run_path(new, relative).read_bytes(), b"workbook")
            with self.assertRaises(ValueError):
                resolve_run_path(new, "../outside.xlsx")
    def test_pre_routing_checkpoint_reaches_pe_with_original_stage_keys(self):
        with TemporaryDirectory() as directory:
            run_dir = Path(directory).resolve()
            state = new_state("old", ticker="600000", company="旧任务")
            state["completed"] = ["historical_financials", "segment_split"]
            save_state(run_dir, state)
            with patch.object(workflow, "_advance", return_value=0) as advance:
                self.assertEqual(cli.main(["--resume", str(run_dir)]), 0)
            self.assertEqual(advance.call_args.args[0], run_dir)
            self.assertEqual(advance.call_args.args[1]["completed"], state["completed"])
            self.assertNotIn("workflow", advance.call_args.args[1])

    def test_run_lookup_excludes_batch_from_partial_matches(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            batch = root / "valuation-tests"
            ordinary = root / "old_600000_01"
            batch_run = batch / "run_600000_02"
            for run in (ordinary, batch_run):
                dump_json(run / "run_state.json", {})
            self.assertEqual(find_run_in_output("600000", root, batch), ordinary)
            self.assertEqual(find_run_in_output(batch_run.name, root, batch), batch_run)
            dump_json(root / "new_600000" / "run_state.json", {})
            with self.assertRaisesRegex(SystemExit, "不唯一"):
                find_run_in_output("600000", root, batch)

    def test_stage_modules_and_help_commands(self):
        for module in corporate_stages.STAGE_MODULES.values():
            self.assertTrue(module.startswith("valuation."))
            self.assertIsNotNone(importlib.util.find_spec(module))
        for module in ("valuation", "valuation.research.split", "valuation.methods.dcf.write", "valuation.batch"):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-m", module, "--help"],
                    cwd=PROJECT_ROOT, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)
