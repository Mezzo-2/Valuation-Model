import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook
from pydantic_ai.models.test import TestModel

from valuation.forecast.financial.earnings import Card, amounts, consolidate, forecast_lines, operating_history
from valuation.forecast.financial.equity import build_pb_forecast
from valuation.methods.pb.calculate import calculate_pb
from valuation.report.workbook.financial_sheets import build_pb_workbook
from valuation.report.workbook.pb_checks import _ExcelEvaluator, certify_pb_workbook
from valuation.research.contracts import SchemaError
from valuation.research.items.gather import gather_financial
from valuation.shared.io import dump_json, load_json
from valuation.shared.state import new_state
from valuation.tests.test_pb_valuation import _synthetic_inputs_and_forecast
from valuation.workflow import _advance


class FinancialEarningsTests(unittest.TestCase):
    def test_task_list_matches_current_income_and_deduction_cards(self):
        income = {"name": "分部收入"}
        tax = {"name": "所得税费用"}
        total = {"name": "归母净利润", "role": "formula"}
        plan = {"segments": [income, total]}
        cards = {"history_lines": [income, tax], "lines": [income, tax]}
        gathered = gather_financial(plan, cards)
        self.assertEqual(gathered["referenced"], ["分部收入", "所得税费用"])
        self.assertEqual(gathered["formula"], ["归母净利润"])
        self.assertEqual(gathered["missing"], [])

        gathered = gather_financial(plan, {**cards, "lines": [income, income, total]})
        self.assertEqual(gathered["referenced"], [])
        self.assertEqual(gathered["missing"], ["所得税费用"])
        self.assertEqual(gathered["duplicate"], ["分部收入"])
        self.assertEqual(gathered["unexpected"], ["归母净利润"])

    def setUp(self):
        self.inputs, self.research, self.fixture = _synthetic_inputs_and_forecast()
        self.history = operating_history(self.inputs)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.research["events"] = [dict(event_id="E1", event_date="2026-10-30", category="operating",
                                        title="经营分析", verified_facts="三季度合并营业收入增长，收入至归母净扣减稳定")]
        self.args = dict(evidence=["E1"], assumptions=[
            dict(year=y, method="金额", value=100, reason="根据已披露历史数据推导")
            for y in self.history["years"]])

    def test_sector_components_and_signed_reconciliation(self):
        for sector, name in (("bank", "利息净收入"), ("broker", "手续费及佣金净收入"), ("insurance", "保险服务收入")):
            self.inputs["security"]["sector"] = sector
            for r in [*self.inputs["historical_annual"], self.inputs["latest_interim"]]:
                r["operating_items"] = {name: 3500, "投资收益": 80, "所得税费用": 50, "营业总成本": 9999}
            lines = operating_history(self.inputs)["lines"]
            names = [line["name"] for line in lines]
            self.assertIn(name, names)
            self.assertIn("投资收益", names)
            self.assertNotIn("营业总成本", names)
            residual = next(line for line in lines if line["name"] == "其他收入净额")
            self.assertEqual(residual["actual"][0], 3000 - 3500 - 80)
            self.assertEqual(sum(x["actual"][0] for x in lines if x["kind"] == "扣减"), 2100)

    def test_net_revenue_does_not_deduct_interest_expense_again(self):
        for row in [*self.inputs["historical_annual"], self.inputs["latest_interim"]]:
            row["operating_items"] = {"所得税费用": 50, "利息支出": 630.78}
            row["revenue_yi"] = 682.74
            row["parent_net_profit_yi"] = 211.02
        notes = {"final_segments": [
            {"name": "中国香港业务", "kind": "收入", "historical_revenue": {"2023A": 145.32, "2024A": 150.34, "2025A": 158.78}},
            {"name": "利息支出", "kind": "扣减", "historical_revenue": {"2023A": 650.72, "2024A": 758.98, "2025A": 630.78}},
            {"name": "所得税费用", "kind": "扣减", "historical_revenue": {"2023A": 57.89, "2024A": 73.1, "2025A": 67.76}},
        ]}
        lines = operating_history(self.inputs, notes=notes)["lines"]
        names = [line["name"] for line in lines]
        self.assertNotIn("利息支出", names)
        residual = next(line for line in lines if line["name"] == "其他净扣减（含少数股东损益）")
        self.assertAlmostEqual(residual["actual"][2], 682.74 - 211.02 - 67.76, places=4)
        self.assertAlmostEqual(
            682.74 - sum(line["actual"][2] for line in lines if line["kind"] == "扣减"),
            211.02,
            places=4,
        )

    def test_missing_year_does_not_drop_disclosed_item(self):
        for index, row in enumerate(self.inputs["historical_annual"]):
            row["operating_items"] = {"投资收益": None if index == 1 else 80 + index, "所得税费用": 50}
        lines = operating_history(self.inputs)["lines"]
        invest = next(line for line in lines if line["name"] == "投资收益")
        self.assertIsNone(invest["actual"][1])
        self.assertEqual(invest["actual"][0], 80)

    def test_period_methods_and_evidence(self):
        ds = self.args["assumptions"]
        ds[0].update(method="规模乘费率", value=1000, rate=0.05)
        ds[1].update(method="增速", value=0.1)
        ds[2].update(method="成交额乘份额乘费率", value=10000, share=.2, rate=.01)
        line = self.history["lines"][0]
        card = Card(**self.args)
        with self.assertRaisesRegex(SchemaError, "一种方法"):
            amounts(card, line, self.history, {"E1"})
        for d in ds:
            d.update(method="规模乘费率", value=1000, rate=0.05)
        card = Card(**self.args, scale_label="资产", rate_label="收益率", historical_drivers=[
            dict(period=y, value=50000, rate=.06, derive="rate", reason="根据历史收入配平")
            for y in self.history["periods"]])
        self.assertEqual(amounts(card, line, self.history, {"E1"}), [50]*3)
        self.assertEqual(card.historical_drivers[-1].rate, 3200/50000)
        with self.assertRaises(SchemaError):
            amounts(card, line, self.history, {"future"})
        with self.assertRaises(SchemaError):
            amounts(card, dict(line, kind="扣减"), self.history, {"E1"})
        card.historical_drivers.pop()
        with self.assertRaises(SchemaError):
            amounts(card, line, self.history, {"E1"})

    def test_copied_percent_unit_conflict_requests_repair(self):
        assumptions = [dict(row) for row in self.args["assumptions"]]
        for d in assumptions:
            d.update(method="增速", value=0)
        assumptions[0]["value"] = 100/3200-1
        assumptions[1].update(method="增速", value=3.0, reason="基准假设增速3.0%，口径与上年相同")
        card = Card(**{**self.args, "assumptions": assumptions})
        line = self.history["lines"][0]
        with self.assertRaisesRegex(SchemaError, "3% 应填写 0.03"):
            amounts(card, line, self.history, {"E1"})
        card.assumptions[1].value = 0.03
        self.assertAlmostEqual(amounts(card, line, self.history, {"E1"})[1], 103.0)

    def test_no_evidence_never_uses_consensus(self):
        self.inputs["consensus_forecast"]["2026"] = {"parent_net_profit_median_yi": 2000}
        self.research["events"][0]["event_date"] = "2027-01-01"
        model = TestModel(custom_output_args={**self.args, "evidence": ["2025A"]})
        cards = forecast_lines(self.inputs, self.history, self.research, self.root, model=model)
        self.assertEqual([line["prediction_origin"] for line in cards["lines"]], ["agent", "agent"])
        earnings = consolidate(cards, self.inputs)
        profit = earnings["annual"]["2026"]["parent_net_profit_yi"]
        self.assertNotEqual(profit, 2000)
        forecast = build_pb_forecast(pb_inputs=self.inputs, pb_research=self.research,
                                     earnings=earnings, run_dir=self.root)
        forecast["peers"] = self.fixture["peers"]
        result = calculate_pb(self.inputs, forecast)
        self.assertEqual(result["valuation_status"], "forward_valued")
        self.assertIsNotNone(result["summary"]["target_price"])
        self.assertNotEqual(result["yearly_results"][0]["full_year_common_profit_yi"], 2000)

    def test_edit_reaches_target_but_consensus_is_display_only(self):
        for key, value in (("inputs", self.inputs), ("research", self.research),
                           ("forecast", self.fixture), ("results", calculate_pb(self.inputs, self.fixture))):
            dump_json(self.root / f"pb_{key}.json", value)
        path = build_pb_workbook(self.root)
        wb = load_workbook(path)
        row = next(c.row for c in wb["总结"]["C"] if c.value == "中性目标价（元）")
        def target():
            return _ExcelEvaluator(wb).eval_cell("总结", f"E{row}")
        price = target()
        ws = wb["收入预测"]
        self.assertNotIn("利润表预测", wb.sheetnames)
        labels = {cell.value: cell.row for cell in ws["A"]}
        self.assertLess(labels["收入构建区"], labels["利润表预测"])
        self.assertLess(labels["利润表预测"], labels["归母净利润"])
        self.assertEqual(ws.row_dimensions[4].height, 18)
        self.assertEqual(ws.row_dimensions[labels["归母净利润"]].height, 18)
        self.assertTrue(ws["I4"].alignment.wrap_text)
        self.assertEqual(ws["I4"].alignment.vertical, "top")
        self.assertIn("2026E  3,300.00 亿元", ws["I4"].value)
        self.assertTrue(ws["I4"].value.startswith("按完整财年金额预测"))
        self.assertNotIn("EVT-001", ws["I4"].value)
        self.assertIn("来源未能核实", ws["I4"].value)
        self.assertFalse(any(ws.row_dimensions[r].hidden for r in range(1, ws.max_row + 1)))
        ws.cell(labels["机构归母利润中位数"], 5).value = 5000
        self.assertEqual(target(), price)
        ws["E4"] = 4000
        self.assertGreater(target(), price)
        ws["E4"] = "-"
        self.assertEqual(target(), "-")
        wb.save(path)
        self.assertFalse(certify_pb_workbook(self.root, path)["pass"])

    def test_sources_resolve_in_notes_and_analyst_materials(self):
        from valuation.report.sources import display_line, source_names
        from valuation.report.workbook.financial_sheets import _assumption_note

        event = dict(event_id="EVT-003", title="合成银行：合成银行年度报告", event_date="2026-03-12")
        extra = dict(event_id="SEARCH-001", title="经营情况公告", event_date="2026-08-26")
        line = dict(self.args, evidence=["EVT-003", "SEARCH-001", "2025A"], source_events=[extra])
        line["assumptions"][0]["reason"] = "EVT-003披露增长，SEARCH-001披露下滑"
        shown = display_line(line, source_names({"events": [event]}))
        note = _assumption_note(shown, self.history["years"])
        self.assertIn("《合成银行年度报告》（2026-03-12）披露增长", note)
        self.assertIn("《经营情况公告》（2026-08-26）披露下滑", note)
        self.assertIn("2025年年度报告", note)
        self.assertNotRegex(note, r"(EVT|SEARCH)-")
        self.assertEqual(line["evidence"][0], "EVT-003")

    def test_mixed_drivers_keep_units_and_profit_links(self):
        drivers = self.fixture["operating"]["lines"][0]["assumptions"]
        for d, target in zip(drivers, (3300, 3400, 3500)):
            d.update(method="成交额乘份额乘费率", value=target*20, share=.5, rate=.1)
        line = self.fixture["operating"]["lines"][0]
        line.update(scale_label="成交额", rate_label="佣金率", historical_drivers=[
            dict(period=y, value=60000, share=.5, rate=.1, derive="rate", reason="按合并收入配平")
            for y in self.history["periods"]])
        path = build_pb_workbook(self.root, inputs=self.inputs, research=self.research,
                                 forecast=self.fixture, results=calculate_pb(self.inputs, self.fixture))
        wb = load_workbook(path)
        ws = wb["收入预测"]
        rows = {cell.value: cell.row for cell in ws["A"]}
        split = wb["主营业务拆分"]
        self.assertFalse(any(c.alignment.wrap_text for row in split for c in row))
        self.assertEqual(split.row_dimensions[split.max_row].height, 18)
        self.assertEqual(ws.cell(rows["市场份额"], 8).value, "%")
        self.assertEqual(ws.cell(rows["成交额"], 8).value, "亿元")
        for col, expected in zip("EFG", (3300, 3400, 3500)):
            self.assertAlmostEqual(_ExcelEvaluator(wb).eval_cell("收入预测", f"{col}{rows['营业收入']}"), expected)
        self.assertAlmostEqual(_ExcelEvaluator(wb).eval_cell("收入预测", f"D{rows['营业收入']}"), 3200)
        ws.cell(rows["市场份额"], 7).value = 0
        self.assertEqual(_ExcelEvaluator(wb).eval_cell("收入预测", f"G{rows['营业收入']}"), 0)
        ws.cell(rows["市场份额"], 7).value = None
        self.assertEqual(_ExcelEvaluator(wb).eval_cell("收入预测", f"G{rows['归母净利润']}"), "-")

    def test_query_retries_only_transient_failures_and_caches_by_cutoff(self):
        from valuation.research.events import _query
        client = Mock()
        client.call.side_effect = [TimeoutError(), {"hits": [1]}, {"hits": [2]}, ValueError("字段错误")]
        args = client, "announcement", {"query": "息差"}, self.root, "q01"
        with patch("valuation.research.events.time.sleep") as sleep:
            self.assertEqual(_query(*args, "2026-12-15"), {"hits": [1]})
            self.assertEqual(_query(*args, "2026-12-15"), {"hits": [1]})
            self.assertEqual(_query(*args, "2026-12-16"), {"hits": [2]})
            with self.assertRaises(ValueError):
                _query(*args, "2026-12-17")
            sleep.assert_called_once_with(1)
            self.assertEqual(client.call.call_count, 4)

    def test_failure_retries_with_event_keys_available_to_repair(self):
        from valuation.research.repair import StructuredStep
        bad = Card(**{**self.args, "evidence": ["E1（带说明）"]})
        good = Card(**self.args)
        def repair(step, errors, draft):
            self.assertIn("E1", step.input_evidence)
            return good
        with patch.object(StructuredStep, "run", side_effect=[bad, bad, bad, good]) as run, patch.object(
            StructuredStep, "repair_business", repair
        ):
            cards = forecast_lines(self.inputs, self.history, self.research, self.root, model=TestModel())
            self.assertEqual(run.call_count, 4)
            self.assertFalse(cards["gaps"])

    def test_common_scheduler_resume_and_one_card_repair(self):
        for file, data in (("route_evidence", {}), ("pb_inputs", self.inputs), ("pb_research", self.research)):
            dump_json(self.root / f"{file}.json", data)
        state = new_state("test", ticker="600036", company="合成银行", business_type="financial")
        state["completed"] = ["historical_financials"]
        model = TestModel(custom_output_args={**self.args, "assumptions": [
            {**driver, "direction": "正" if driver["value"] > 0 else "负" if driver["value"] < 0 else "零"}
            for driver in self.args["assumptions"]
        ]})
        def analyst(deps, *, model=None):
            from valuation.report.research_dossier.pb_materials import render_pb_chapters
            spec = deps.spec
            self.assertIn("逐项假设", deps.pack_text)
            self.assertIn("估值结果与同业", deps.pack_text)
            return render_pb_chapters(spec["inputs"], spec["research"], spec["forecast"], spec["results"])

        def fake_split(run_dir):
            dump_json(run_dir / "split_plan.json", {
                "company": "合成银行", "ticker": "600036.SH", "caliber": "official",
                "official_parents": ["营业收入"],
                "segments": [{"name": "合并营业收入", "parent": "营业收入"}],
            })
            return {"split_plan": {"segments": [{"name": "合并营业收入"}]}}

        def fake_fill(run_dir):
            annual = self.inputs["historical_annual"]
            return {
                "company": "合成银行", "ticker": "600036.SH",
                "historical_periods": [row["period_label"] for row in annual],
                "final_segments": [{
                    "name": "合并营业收入", "parent": "营业收入", "kind": "收入",
                    "historical_revenue": {row["period_label"]: row["revenue_yi"] for row in annual},
                    "data_quality": {row["period_label"]: "有据可查" for row in annual},
                    "source_refs": ["S1"], "note": "[有据可查] 合并收入",
                }],
                "sources": [{"source_id": "S1", "source_title": "年报", "summary": "合并收入"}],
                "split_explanation": {"拆分逻辑": "单一收入口径", "结构变化": "稳定", "其他业务说明": "无", "来源文件": "年报"},
                "final_rationale": "按合并收入建模",
            }

        with patch("valuation.forecast.financial.earnings.build_chat_model", return_value=model) as build, \
                patch("valuation.report.research_dossier.analyst_agent.compile_dossier", side_effect=analyst) as writer, \
                patch("valuation.research.split.collect.run_live_split", side_effect=fake_split), \
                patch("valuation.research.split.history_agent.run_live_hist_fill", side_effect=fake_fill), \
                patch("valuation.research.segment_research.brief_agent.run_live_brief", return_value={"ok": True}), \
                patch("valuation.methods.pe.peer_valuation.peer_agent.nominate_pb_peers", return_value=[]):
            _advance(self.root, state)
            writer.assert_called_once()
            self.assertEqual(state["selected_methods"], ["pb"])
            self.assertEqual(state["gates"]["certify"], "PASS")
            self.assertEqual(state["gates"]["valuation"], "INCOMPLETE")
            self.assertEqual(load_json(self.root / "earnings.json")["annual"]["2026"]["revenue_yi"], 100)
            _advance(self.root, state)
            self.assertEqual(build.call_count, 1)
            from valuation.shared.io import item_dir
            (item_dir(self.root, "合并营业收入") / "forecast.json").write_text("{}")
            _advance(self.root, state)
            self.assertEqual(build.call_count, 2)
            self.assertEqual(state["gates"]["certify"], "PASS")


class ForecastRepairTests(unittest.TestCase):
    def test_signed_history_infers_three_years_without_copying_consensus(self):
        from valuation.forecast.financial.earnings import infer_amount_path

        path = infer_amount_path(
            [18.46, 60.85, -81.60], [2026, 2027, 2028],
            [
                {"period": "2023A", "value": 18.46, "source": "年报"},
                {"period": "2024A", "value": 60.85, "source": "年报"},
                {"period": "2025A", "value": -81.60, "source": "年报"},
                {"period": "2025Q3", "value": -88.27, "source": "中期"},
                {"period": "2026Q3", "value": 23.36, "source": "中期"},
            ],
        )
        self.assertEqual([row["value"] for row in path], [30.03, 24.25, 18.46])
        self.assertTrue(all(row["method"] == "金额" for row in path))

    def test_old_empty_card_is_not_reused_and_one_gap_does_not_sum_partial_lines(self):
        from valuation.forecast.financial.earnings import Card, consolidate, forecast_lines

        inputs = {"security": {"company": "合成银行", "sector": "bank", "ticker": "600036.SH"},
                  "valuation_date": "2026-12-15", "consensus_forecast": {"2026": {"parent_net_profit_median_yi": 2000}}}
        history = {
            "gaps": [], "years": [2026, 2027, 2028], "annual_count": 3, "interim_reference": None,
            "lines": [
                {"name": "公允价值变动收益", "kind": "收入", "actual": [18.46, 60.85, -81.60], "comparables": [
                    {"period": "2025A", "value": -81.60, "source": "年报"},
                    {"period": "2025Q3", "value": -88.27, "source": "中期"},
                    {"period": "2026Q3", "value": 23.36, "source": "中期"},
                ]},
                {"name": "利息净收入", "kind": "收入", "actual": [100, 100, 100]},
            ],
        }
        research = {"events": [], "quantified_adjustments": []}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            from valuation.shared.io import item_dir
            dump_json(item_dir(root, "公允价值变动收益") / "forecast.json", {
                "version": "stale",
                "card": Card(evidence=["历史"], assumptions=[], gap="无法确定未来").model_dump(),
            })
            with patch("valuation.research.repair.StructuredStep.run", side_effect=[
                Card(evidence=[source], assumptions=[
                    dict(year=y, method="金额", value=v, reason="根据上年剩余期间推算全年金额")
                    for y, v in zip(history["years"], values)])
                for source, values in [("2025A", [32, 28, 22]), ("历史", [110, 115, 120])]
            ]) as calls:
                cards = forecast_lines(inputs, history, research, root, model=TestModel())
                self.assertEqual(calls.call_count, 2)
            fair = next(line for line in cards["lines"] if line["name"] == "公允价值变动收益")
            self.assertEqual(fair["values"], [32, 28, 22])
            saved = load_json(item_dir(root, "公允价值变动收益") / "forecast.json")
            self.assertTrue(saved["card"]["assumptions"])
            fair_path = item_dir(root, "公允价值变动收益") / "forecast.json"
            fair_before = fair_path.read_bytes(), fair_path.stat().st_mtime_ns
            (item_dir(root, "利息净收入") / "forecast.json").write_text("{}")
            with patch("valuation.research.repair.StructuredStep.run", return_value=Card(
                evidence=["历史"], assumptions=[dict(year=y, method="金额", value=v, reason="根据历史趋势估计未来水平")
                                                for y, v in zip(history["years"], [110, 115, 120])])) as retry:
                resumed = forecast_lines(inputs, history, research, root, model=TestModel())
            self.assertEqual(retry.call_count, 1)
            self.assertEqual(len(resumed["lines"]), 2)
            self.assertEqual(fair_before, (fair_path.read_bytes(), fair_path.stat().st_mtime_ns))
            cards["lines"] = [line for line in cards["lines"] if line["name"] != "利息净收入"]
            cards["gaps"] = ["利息净收入：缺历史"]
            self.assertEqual(consolidate(cards, inputs)["annual"], {})
            cards["gaps"] = []
            cards["lines"] = [fair]
            cards["history_lines"] = [history["lines"][0]]
            cards["limits"] = ["公允价值变动收益：已补搜，仍无直接证据"]
            annual = consolidate(cards, inputs)["annual"]
            self.assertAlmostEqual(annual["2026"]["revenue_yi"], 32, places=2)
            self.assertNotEqual(annual["2026"]["parent_net_profit_yi"], 2000)


class FinancialAgentRegressionTests(unittest.TestCase):
    def test_credit_cost_evidence_and_remaining_period(self):
        from valuation.research.items.brief_agent import prepare
        from valuation.forecast.financial.earnings import check_remaining, remaining_check
        name = "信用减值损失"
        events = {"E1": ["2026-08-28", "半年报", "信用成本0.70%"],
                  "E2": ["2026-08-28", "信用减值损失", ""]}
        brief = prepare(dict(kind="financial", item_id=name, name=name, events=events,
                             annual_actual=[395.86, 400.0, 410.0]))
        self.assertTrue(brief["sufficient"])
        check = remaining_check({"comparables": [
            {"period": period, "value": value} for period, value in
            [("2025A", 395.86), ("2025Q3", 333.51), ("2026Q3", 417.75), ("2026H1", 291.77)]
        ]}, 2026)
        self.assertAlmostEqual(check["prior_remaining"], 62.35)
        with self.assertRaisesRegex(SchemaError, "-25.75"):
            check_remaining(name, check, 392, "维持原预测", ["E1"], events)
        check_remaining(name, check, 392, "第四季度预计净转回25.75亿元，属于估计而非已发生事项", [], events)
        check_remaining(name, check, 480.10, "第四季度持平", ["E1"], events)

    def test_empty_search_still_returns_to_agent(self):
        from valuation.research.repair import StructuredStep
        inputs, research, _ = _synthetic_inputs_and_forecast()
        history = operating_history(inputs)
        history["lines"] = history["lines"][:1]
        research["events"] = []
        search = Mock(return_value=[])
        good = Card(evidence=["2025A"], assumptions=[
            dict(year=y, method="金额", value=3010, reason="根据已披露历史数据推导")
            for y in history["years"]])
        with tempfile.TemporaryDirectory() as path, patch.object(
            StructuredStep, "run", side_effect=[Card(evidence=[], assumptions=[], gap="请查最新业务规模"), good]
        ) as step:
            result = forecast_lines(inputs, history, research, Path(path), model=TestModel(), search=search)
            self.assertEqual(step.call_count, 2)
            self.assertEqual(search.call_count, 2)
            self.assertEqual(result["lines"][0]["values"], [3010]*3)
            cached = forecast_lines(inputs, history, research, Path(path), model=TestModel(), search=search)
            self.assertEqual(cached["lines"][0]["prediction_origin"], "cache")

    def test_cover_geometry(self):
        from openpyxl import Workbook
        from valuation.report.workbook.cover import write_cover_points
        for count in (1, 4):
            sheet = Workbook().active
            points = [dict(title="盈利能力", text="跟踪息差变化") for _ in range(count)]
            write_cover_points(sheet, 19, dict(thesis=points, outlook=points, risks=points))
            self.assertEqual(sheet["A19"].value, "投资逻辑")
            self.assertEqual(sheet["G19"].value, "未来展望")
            self.assertIn("B20:E20", sheet.merged_cells)
            self.assertIn("H20:K20", sheet.merged_cells)
            self.assertEqual(sheet.cell(21+count, 1).value, "主要风险")
            self.assertIn("不构成投资建议", sheet.cell(22+2*count, 1).value)

    def test_default_search_opens_client_and_matches_alias(self):
        from valuation.research.events import search_item_announcements
        with tempfile.TemporaryDirectory() as tmp, patch("valuation.comein.comein.ComeinClient") as factory:
            client = factory.return_value.__enter__.return_value
            client.call.return_value = [{"date": "2026-08-28", "title": "半年报", "chunkText": "信用成本上行"}]
            lookup = search_item_announcements(None, "2026-12-01", Path(tmp)/"mcp")
            rows = lookup(dict(name="信用减值损失", queries=["信用成本"]))
            self.assertEqual(rows[0]["verified_facts"], "信用成本上行")
            client.call.assert_called_once()
            factory.return_value.__exit__.assert_called_once()
