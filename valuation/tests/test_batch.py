from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from valuation.batch import runner as batch
from valuation.shared.io import dump_json
from valuation.shared.markets import market_of
from valuation.shared.state import load_state, save_state


def simulated_valuation(run_dir: Path, state: dict) -> int:
    ticker = state["ticker"]
    fresh = not state["completed"]
    if fresh:
        state["completed"] = ["historical_financials"]
        state["current_stage"] = "historical_financials"
        save_state(run_dir, state)
    print("== segment_split ==")
    if ticker == "002230" and fresh:
        print("ValueError: 模拟拆分异常")
        raise SystemExit("segment_split failed with 1")
    if ticker == "usSLOW" and fresh:
        time.sleep(30)

    (run_dir / "deliverables").mkdir(parents=True, exist_ok=True)
    workbook = run_dir / "deliverables" / "model.xlsx"
    workbook.write_bytes(b"simulated workbook")
    (run_dir / "deliverables" / "research_dossier.md").write_text("模拟底稿", encoding="utf-8")
    dump_json(run_dir / "deliverables" / "snapshot.json", {
        "ticker": ticker, "valuation": {"rating": "观察", "upside": -0.125},
        "dcf": {"status": "unavailable", "gaps": ["模拟 DCF 缺口"]},
    })
    dump_json(run_dir / "deliverables" / "certify.json", {"pass": True, "calc_fails": [], "format_fails": ["模拟格式告警"]})
    state.update(status="done", completed=[*state["completed"], "certify"], workbook=str(workbook))
    save_state(run_dir, state)
    return 0


class DefaultCaseTests(unittest.TestCase):
    def test_industry_coverage_by_market(self):
        expected = {
            "A": set((
                "农林牧渔 基础化工 钢铁 有色金属 电子 汽车 家用电器 食品饮料 纺织服饰 轻工制造 "
                "医药生物 公用事业 交通运输 房地产 商贸零售 社会服务 银行 非银金融 综合 建筑材料 "
                "建筑装饰 电力设备 机械设备 国防军工 计算机 传媒 通信 煤炭 石油石化 环保 美容护理"
            ).split()),
            "HK": set((
                "能源业 原材料业 工业 非必需性消费 必需性消费 医疗保健业 电讯业 公用事业 "
                "金融业 地产建筑业 资讯科技业 综合企业"
            ).split()),
        }
        cases = batch.load_cases(batch.DEFAULT_CASES)
        for case in cases:
            self.assertTrue(case["purpose"].strip(), case["ticker"])
        for market, industries in expected.items():
            counts = Counter(c["industry"] for c in cases if market_of(c["ticker"]) == market)
            self.assertEqual(set(counts), industries)
            for industry, count in counts.items():
                limit = {("A", "非银金融"): 2, ("HK", "金融业"): 3}.get((market, industry), 1)
                self.assertLessEqual(count, limit, (market, industry))

    def test_financial_subsectors_and_accounting_pairs(self):
        cases = {case["ticker"]: case for case in batch.load_cases(batch.DEFAULT_CASES)}
        for a, h in [
            ("600036", "hk00005"),  # 银行
            ("601318", "hk01299"),  # 保险
            ("600030", "hk06030"),  # 券商
            ("600938", "hk00883"),  # 油气
            ("600941", "hk00941"),  # 电信
            ("000898", "hk00347"),  # 钢铁
        ]:
            with self.subTest(a=a, h=h):
                self.assertIn(a, cases)
                self.assertIn(h, cases)

    def test_results_keep_case_metadata_after_execution(self):
        cases = batch.load_cases(batch.DEFAULT_CASES)
        first = cases[0]
        latest = {first["ticker"]: {"ticker": first["ticker"], "status": "failed"}}
        with tempfile.TemporaryDirectory() as directory:
            batch.write_results(Path(directory), cases, latest)
            with (Path(directory) / "results.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), len(cases))
        for case, row in zip(cases, rows):
            self.assertEqual(row["industry"], case["industry"])
            self.assertEqual(row["purpose"], case["purpose"])


class BatchTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.directory = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.output = self.directory / "batches"
        self.cases = self.directory / "cases.json"
        real_popen = subprocess.Popen

        def spawn(command, **kwargs):
            # 保留真实模型 CLI 的参数解析、目录分配、断点读写及子进程退出行为。
            simulated = [*command[:3], "valuation.tests.test_batch", "--simulate", *command[4:]]
            return real_popen(simulated, **kwargs)

        resources.enter_context(patch.object(batch, "BATCH_OUTPUT_DIR", self.output))
        resources.enter_context(patch.object(batch.subprocess, "Popen", side_effect=spawn))
        self.stdout = resources.enter_context(redirect_stdout(io.StringIO()))

    def start_batch(self, tickers, timeout=None, exit_code=1):
        dump_json(self.cases, {"cases": [{"ticker": ticker, "name": ticker} for ticker in tickers]})
        args = ["--cases", str(self.cases)]
        if timeout is not None:
            args.extend(["--timeout", timeout])
        self.assertEqual(batch.main(args), exit_code)
        [self.batch_dir] = self.output.iterdir()

    def rows(self):
        with (self.batch_dir / "results.csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def events(self):
        return [json.loads(line) for line in (self.batch_dir / "batch.log.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_failure_continues_and_retry_reuses_only_failed_checkpoint(self):
        with (
            patch.object(batch, "monotonic", side_effect=[0, 1.25, 2, 5.5, 6, 7]),
            patch.object(batch, "run_model", wraps=batch.run_model) as run_model,
        ):
            self.start_batch(["603893", "002230", "hk09992"])
        self.assertEqual([call.args[3] for call in run_model.call_args_list], [None] * 3)
        rows = self.rows()
        self.assertEqual([row["status"] for row in rows], ["success", "failed", "success"])
        self.assertEqual(rows[0]["rating"], "观察")
        self.assertEqual(rows[0]["upside_pct"], "-12.50%")
        self.assertTrue((self.batch_dir / rows[0]["workbook"]).is_file())
        self.assertEqual(rows[1]["ticker"], "002230")
        self.assertEqual(rows[1]["stage"], "segment_split")
        self.assertIn("模拟拆分异常", rows[1]["error"])
        self.assertEqual(rows[1]["rating"], "")
        self.assertEqual(rows[1]["upside_pct"], "")
        self.assertEqual(rows[1]["elapsed_seconds"], "3.5")
        self.assertEqual(rows[1]["total_elapsed_seconds"], "3.5")
        self.assertEqual(rows[2]["dcf_status"], "unavailable")

        original = self.events()
        failed = original[3]
        self.assertEqual(failed["total_elapsed_seconds"], 3.5)
        state = load_state(self.batch_dir / failed["run_dir"])
        self.assertEqual(state["completed"], ["historical_financials"])

        # 模拟升级前的日志，累计耗时应从单次耗时重建。
        for event in original:
            event.pop("total_elapsed_seconds", None)
        with (self.batch_dir / "batch.log.jsonl").open("w", encoding="utf-8") as stream:
            for event in original:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            stream.write('{"incomplete":')
        resume = ["--resume", self.batch_dir.name]
        self.assertEqual(batch.main(resume), 1)
        self.assertEqual(self.events(), original)
        self.assertEqual(self.rows()[1]["total_elapsed_seconds"], "3.5")
        with patch.object(batch, "monotonic", side_effect=[8, 10.75]):
            self.assertEqual(batch.main([*resume, "--retry-failed"]), 0)
        retried = self.events()[len(original):]
        self.assertEqual([(e["ticker"], e["status"]) for e in retried], [("002230", "running"), ("002230", "success")])
        self.assertEqual(retried[-1]["run_id"], failed["run_id"])
        self.assertNotEqual(retried[-1]["log"], failed["log"])
        self.assertTrue((self.batch_dir / failed["log"]).is_file())
        rows = self.rows()
        self.assertEqual([row["status"] for row in rows], ["success"] * 3)
        self.assertEqual(rows[1]["elapsed_seconds"], "2.75")
        self.assertEqual(rows[1]["total_elapsed_seconds"], "6.25")
        self.assertEqual(retried[-1]["total_elapsed_seconds"], 6.25)
        self.assertIn("[002230] success | 本次耗时 2.75 秒 | 累计耗时 6.25 秒", self.stdout.getvalue())
        self.assertEqual(batch.main(resume), 0)
        self.assertEqual(self.rows()[1]["total_elapsed_seconds"], "6.25")

    def test_timeout_keeps_checkpoint_and_continues(self):
        self.start_batch(["usSLOW", "603893"], timeout="2")
        failed, success = self.rows()
        self.assertEqual((failed["status"], success["status"]), ("failed", "success"))
        self.assertEqual(failed["stage"], "segment_split")
        self.assertIn("超过 2 秒", failed["error"])
        self.assertGreaterEqual(float(failed["total_elapsed_seconds"]), 2)
        self.assertTrue((self.batch_dir / self.events()[1]["run_dir"] / "run_state.json").is_file())

    def test_resume_continues_interrupted_and_pending_cases(self):
        run_model = batch.run_model

        def interrupt(case, *args):
            if case["ticker"] == "usAAPL":
                raise KeyboardInterrupt
            return run_model(case, *args)

        with patch.object(batch, "run_model", side_effect=interrupt):
            self.start_batch(["603893", "usAAPL", "hk09992"], exit_code=130)
        rows = self.rows()
        self.assertEqual([row["status"] for row in rows], ["success", "interrupted", "pending"])
        self.assertEqual(rows[1]["total_elapsed_seconds"], rows[1]["elapsed_seconds"])
        self.assertEqual(rows[2]["total_elapsed_seconds"], "")
        original = self.events()
        self.assertEqual(batch.main(["--resume", self.batch_dir.name]), 0)
        self.assertEqual([row["status"] for row in self.rows()], ["success"] * 3)
        self.assertEqual([event["ticker"] for event in self.events()[len(original):]],
                         ["usAAPL", "usAAPL", "hk09992", "hk09992"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--simulate"]:
        from valuation import workflow as pipeline

        with patch.object(pipeline, "_advance", simulated_valuation), patch(
            "valuation.routing.classify_security", return_value={"business_type": "corporate", "industry": {}}
        ):
            from valuation.cli import main
            raise SystemExit(main(sys.argv[2:]))
    unittest.main()
