from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from valuation import corporate_stages as pipeline, workflow
from valuation.forecast.corporate.operating_cost.cost_agent import run_live_cost
from valuation.forecast.corporate.operating_cost.schema import FORECAST_KEYS
from valuation.research.segment_research.brief_agent import _brief_input_version, run_live_brief
from valuation.research.segment_research.forecast_agent import _forecast_input_version, run_live_forecast
from valuation.research.segment_research.schema import require_forecast
from valuation.research.split.annual_repair import MAPPING_READY, mapping_proposal_path, propose_annual_mapping
from valuation.research.split.schema import REVENUE_SCOPE
from valuation.research.contracts import SchemaError
from valuation.shared.io import item_dir, dump_json, load_json
from valuation.shared.state import load_state, new_state, save_state


def response(info, payload):
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])


class ArtifactRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.facts = {"company": "示例公司", "ticker": "000001", "unit": "亿元", "as_of": "2026-09-01",
                      "hist_periods": ["2025A"], "forecast_periods": ["2026E"],
                      "income": {REVENUE_SCOPE: [100.0], "所得税费用": [4.0], "税前利润": [20.0]}}
        self.segment = {"name": "业务甲", "parent": "业务甲", "historical_revenue": {"2025A": 100.0}}
        self.notes = {"final_segments": [self.segment], "ts": "2026-09-01T01:00:00"}
        dump_json(self.root / "facts.json", self.facts)
        dump_json(self.root / "segment_split_notes.json", self.notes)

    def test_forecast_format_correction_and_repair_receive_original_output(self):
        valid = {"method": "收入增速法", "final_forecast": {"收入增速": {"2026E": 0.1}},
                 "final_rationale": "按已有订单推算"}
        calls = []
        malformed = '{"method": "收入增速法", "final_forecast":'

        def model(messages, info):
            if "previous_errors" not in str(messages):
                calls.append("generate")
                return response(info, malformed)
            calls.append("repair")
            self.assertIn("final_forecast", str(messages))
            return response(info, {"action": "repair", "target": "forecast",
                                   "reason": "补齐结构", "candidate": valid})

        with patch("valuation.research.segment_research.forecast_agent.build_chat_model", return_value=FunctionModel(model)):
            result = run_live_forecast(self.root, "业务甲", {})
        self.assertEqual(calls, ["generate", "generate", "repair"])
        self.assertEqual(result["final_forecast"], valid["final_forecast"])
        [repair] = (self.root / "work/runtime/repair").rglob("attempt_1.json")
        record = load_json(repair)
        self.assertIn("final_forecast", record["material"]["failed_output"]["parts"])
        self.assertEqual(record["status"], "accepted")

    def test_forecast_plain_text_can_recover_in_one_format_correction(self):
        valid = {"method": "收入增速法", "final_forecast": {"收入增速": {"2026E": 0.1}},
                 "final_rationale": "按已有订单推算"}
        responses = iter((ModelResponse(parts=[TextPart("## 方法与权重判断")]), valid))

        def model(messages, info):
            value = next(responses)
            if isinstance(value, ModelResponse):
                return value
            return response(info, value)

        with patch("valuation.research.segment_research.forecast_agent.build_chat_model", return_value=FunctionModel(model)):
            result = run_live_forecast(self.root, "业务甲", {})
        self.assertEqual(result["final_forecast"], valid["final_forecast"])
        self.assertFalse((self.root / "work/runtime/repair").exists())

    def test_brief_repairs_real_output_shape_and_writes_both_copies(self):
        payload = {"facts": [], "sellside": [], "event_timeline": [], "key_findings": [],
                   "excluded": [{"reason": "行业总量"}], "gaps": []}
        actions = []

        def model(messages, info):
            if "previous_errors" not in str(messages):
                actions.append("generate")
                return response(info, payload)
            actions.append("repair")
            candidate = {**payload, "excluded": ["行业总量，排除"]}
            if actions.count("repair") == 1:
                candidate["gaps"] = ["模型修改了原本有效的字段"]
            return response(info, {"action": "repair", "target": "research_brief", "reason": "整理排除理由",
                                   "candidate": candidate})

        with patch("valuation.research.segment_research.brief_agent.ComeinClient"), patch(
            "valuation.research.segment_research.brief_agent.build_chat_model", return_value=FunctionModel(model)
        ):
            brief = run_live_brief(self.root, "业务甲")
        self.assertEqual(actions, ["generate", "generate", "repair", "repair"])
        self.assertEqual(brief["excluded"], ["行业总量，排除"])
        self.assertEqual(brief["gaps"], [])
        from valuation.shared.io import segment_artifact
        self.assertEqual(load_json(segment_artifact(self.root, "research_brief", "业务甲")), brief)
        self.assertFalse((self.root / "logs/evidence/research_brief_业务甲.json").exists())
        [failure] = (self.root / "work/runtime/repair").rglob("latest_failure.json")
        self.assertEqual(load_json(failure)["draft"], payload)
        self.assertEqual(len(load_json(failure)["original_responses"]), 2)
        [first] = (self.root / "work/runtime/repair").rglob("attempt_1.json")
        self.assertEqual(load_json(first)["status"], "rejected")
        self.assertIn("gaps 已通过类型校验", load_json(first)["errors"][0])

    def test_cost_tax_repair_uses_history_and_same_fault_cannot_reset_budget(self):
        original = {key: {"2026E": 0.1} for key in FORECAST_KEYS if key != "tax_rate"}
        original["rationale"] = "历史毛利率为10%"
        attempts = []

        def model(messages, info):
            if "previous_errors" not in str(messages):
                return response(info, original)
            attempts.append(str(messages))
            return response(info, {"action": "repair", "target": "cost_assumptions", "reason": "沿用历史有效税率",
                                   "evidence_refs": ["historical_tax_rate"] if len(attempts) == 2 else [],
                                   "candidate": {**original, "tax_rate": {"2026E": 0.2},
                                                 "rationale": "2025A税费4亿元、税前利润20亿元，2026E沿用20%"}})

        with patch("valuation.forecast.corporate.operating_cost.cost_agent.ComeinClient"), patch(
            "valuation.forecast.corporate.operating_cost.cost_agent.build_chat_model", return_value=FunctionModel(model)
        ):
            result = run_live_cost(self.root)
            import shutil
            shutil.rmtree(self.root / "logs", ignore_errors=True)
            self.assertEqual(run_live_cost(self.root)["tax_rate"], result["tax_rate"])
        self.assertEqual(len(attempts), 2)
        self.assertIn("实际税费轨迹", attempts[1])
        self.assertEqual(load_json(item_dir(self.root, "cost") / "forecast.json")["tax_rate"], {"2026E": 0.2})
        [first] = (self.root / "work/runtime/repair").rglob("attempt_1.json")
        [second] = (self.root / "work/runtime/repair").rglob("attempt_2.json")
        self.assertEqual(load_json(first)["status"], "rejected")
        self.assertEqual(load_json(second)["status"], "accepted")

    def test_rejected_candidates_cannot_replace_an_existing_artifact(self):
        path = item_dir(self.root, "cost") / "forecast.json"
        dump_json(path, {"previous": True})
        repair = Mock(return_value={"action": "repair", "target": "other_file", "reason": "无效", "candidate": {}})

        def model(messages, info):
            candidate = repair() if "previous_errors" in str(messages) else {"rationale": "缺字段"}
            return response(info, candidate)

        with patch("valuation.forecast.corporate.operating_cost.cost_agent.ComeinClient"), patch(
            "valuation.forecast.corporate.operating_cost.cost_agent.build_chat_model", return_value=FunctionModel(model)
        ):
            for _ in range(2):
                with self.assertRaisesRegex(SchemaError, "两轮已用完"):
                    run_live_cost(self.root)
        self.assertEqual(repair.call_count, 2)
        self.assertEqual(load_json(path), {"previous": True})

    def test_bad_card_reruns_only_its_segment_and_method_writeback_recovers(self):
        sibling = {"name": "业务乙", "parent": "业务乙", "historical_revenue": {"2025A": 12.0}}
        self.notes["final_segments"].append(sibling)
        dump_json(self.root / "segment_split_notes.json", self.notes)
        for row, other in ((self.segment, sibling), (sibling, self.segment)):
            name = row["name"]
            brief = {"ticker": self.facts["ticker"], "segment": name, "ts": "2026-09-02T12:00:00",
                     "input_fingerprint": _brief_input_version(self.facts, row, [other["name"]]),
                     **dict.fromkeys(("facts", "sellside", "event_timeline", "key_findings", "excluded", "gaps"), [])}
            from valuation.shared.io import segment_artifact
            dump_json(segment_artifact(self.root, "research_brief", name), brief)
            card = require_forecast({"segment": name, "method": "收入增速法", "final_forecast": {"收入增速": {"2026E": 0.1}}},
                                    self.facts, notes_seg=row)
            card.update(input_fingerprint=_forecast_input_version(self.facts, row, brief), why_method="有历史轨迹")
            dump_json(segment_artifact(self.root, "forecast_notes", name), card)
        segment_artifact(self.root, "forecast_notes", "业务乙").write_text("{broken", encoding="utf-8")

        self.assertEqual(pipeline._forecasts_to_run(self.root), ["业务乙"])
        recovered = load_json(self.root / "segment_split_notes.json")["final_segments"][0]
        self.assertFalse(recovered.get("预测方法"))
        self.assertNotIn("why_method", recovered)
        state = new_state("test", ticker="000001", company="示例公司", route="corporate")
        state["completed"] = pipeline.STAGES.copy()
        dump_json(self.root / "dcf_inputs.json", {"previous": True})
        pipeline.check_artifacts(self.root, state)
        self.assertEqual(state["completed"], pipeline.STAGES[:3])
        self.assertTrue(state["refresh_dcf"])

    def test_pipeline_does_not_apply_legacy_mapping_proposal(self):
        plan = {"official_parents": ["新业务", "另一业务"],
                "segments": [{"name": "新业务", "parent": "新业务"}, {"name": "另一业务", "parent": "另一业务"}]}
        official = {"rows": [{"name": "旧业务", "period": "2025A", "revenue_yi": 40.0},
                             {"name": "另一业务", "period": "2025A", "revenue_yi": 60.0}]}
        quote = "2025年比较数据已重述，旧业务更名为新业务，口径一致。"
        hits = [{"title": "示例公司2025年年度报告", "institution": "示例公司", "snippet": quote}]
        dump_json(self.root / "split_plan.json", plan)
        gaps = {"新业务": ["2025A"]}

        def model(messages, info):
            prompt = next(part.content for message in messages for part in message.parts if part.part_kind == "user-prompt")
            ref = next(iter(json.loads(prompt)["evidence"]))
            mapping = {"year": "2025A", "parent": "新业务", "source_rows": ["旧业务"], "source_ref": ref,
                       "quote": quote, "evidence": "示例公司年度报告披露同口径更名"}
            return response(info, {"action": "repair", "target": "split_plan", "reason": "原文明确更名",
                                   "evidence_refs": [ref], "candidate": {**plan, "annual_parent_mapping": [mapping]}})

        with self.assertRaises(SystemExit) as signal:
            propose_annual_mapping(self.root, self.facts, plan, official, gaps, hits, SchemaError(["历史回填失败"]),
                                   model=FunctionModel(model))
        self.assertEqual(signal.exception.code, MAPPING_READY)
        proposal = load_json(mapping_proposal_path(self.root))
        self.assertEqual(load_json(self.root / "split_plan.json"), plan)
        state = new_state("test", ticker="000001", company="示例公司", route="corporate")
        state["completed"] = pipeline.STAGES.copy()
        with patch.object(pipeline, "check_artifacts"):
            self.assertEqual(workflow._advance(self.root, state), 0)
        self.assertEqual(load_json(self.root / "split_plan.json"), plan)
        self.assertEqual(load_json(mapping_proposal_path(self.root)), proposal)

    def test_missing_mapping_evidence_preserves_plan_and_failure(self):
        plan = {"segments": [], "official_parents": []}
        dump_json(self.root / "split_plan.json", plan)
        model = Mock()
        with self.assertRaisesRegex(SchemaError, "缺父项"):
            propose_annual_mapping(self.root, self.facts, plan, {"rows": []}, {"父项": ["2025A"]}, [],
                                   SchemaError(["缺父项"]), model=model)
        model.assert_not_called()
        self.assertEqual(load_json(self.root / "split_plan.json"), plan)
        self.assertFalse(mapping_proposal_path(self.root).exists())

    def test_certify_rebuilds_missing_workbook_then_preserves_formula_failure(self):
        state = new_state("test", ticker="000001", company="示例公司", route="corporate")
        state["completed"] = pipeline.STAGES[:-1]
        state["workbook"] = str(self.root / "model.xlsx")
        save_state(self.root, state)
        workbook = Path(state["workbook"])

        def rebuild(_run_dir):
            workbook.write_bytes(b"workbook fixture")
            return workbook

        with patch.object(pipeline, "check_artifacts"), patch(
            "valuation.financial_data.fx.ensure_valuation_fx"
        ), patch.object(pipeline, "build_workbook", side_effect=rebuild) as build, patch.object(
            pipeline, "certify_workbook", return_value={"pass": False, "calc_fails": ["收入预测!D4 公式错误"]},
        ) as certify:
            with self.assertRaises(pipeline.CertificationFailure) as failed:
                workflow._advance(self.root, state)
        self.assertEqual(failed.exception.code, 2)
        build.assert_called_once_with(self.root)
        certify.assert_called_once_with(self.root, workbook.resolve())
        saved = load_state(self.root)
        self.assertEqual((saved["status"], saved["current_stage"]), ("failed", "certify"))
        self.assertEqual(saved["failure"]["details"], ["收入预测!D4 公式错误"])


if __name__ == "__main__":
    unittest.main()
