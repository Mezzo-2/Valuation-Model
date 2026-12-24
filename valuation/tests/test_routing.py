"""路由契约、证据与金融工作流的离线回归。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from pydantic_ai import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from valuation.cli import main
from valuation.financial_data.company_info import build_company_info
from valuation.routing import RoutingError, classify_security, route_agent
from valuation.shared.io import artifacts_dir, dump_json, load_json
from valuation.shared.state import load_state
from valuation.tests.test_pb_valuation import _synthetic_inputs_and_forecast


class RoutingTests(TestCase):
    def setUp(self):
        self.mcp = Mock()
        self.mcp.stock_details.return_value = {"data": [
            {"standardized_info": {"stockFullCode": "00005.HK", "stockShortName": "汇丰控股"}},
            {
                "standardized_info": {"stock_full_code": "hk06030", "stock_short_name": "中信证券"},
                "industry_concepts": {"level1_industry": "金融业", "level2_industry": "其他金融",
                                      "level3_industry": "投资及资产管理"},
                "business_profile": {"main_business": "投资银行、财富管理、资产管理、金融市场等相关金融服务"},
            },
        ]}
        self.reason = "综合券商以净资本驱动"

    def model(self, route="finance", reason=None):
        def respond(messages, info):
            self.assertEqual(len(messages), 1)
            self.assertFalse(info.function_tools)
            self.assertFalse(info.output_tools)
            return ModelResponse(parts=[TextPart(json.dumps({
                "route": route, "reason": self.reason if reason is None else reason,
            }))])
        return FunctionModel(respond)

    def test_one_turn_uses_matched_listing_data_without_reclassifying(self):
        respond = self.model()

        def inspect(messages, info):
            prompt = next(part.content for part in messages[0].parts if isinstance(part, UserPromptPart))
            self.assertNotIn("汇丰控股", prompt)
            self.assertIn("投资及资产管理", prompt)
            self.assertIn("投资银行、财富管理、资产管理、金融市场等相关金融服务", prompt)
            return respond.function(messages, info)

        evidence = classify_security("hk06030", "中信证券", mcp=self.mcp, model=FunctionModel(inspect))
        self.assertEqual(evidence["route"], "finance")
        self.assertEqual(evidence["reason"], self.reason)
        self.assertEqual(evidence["industry_levels"], ["金融业", "其他金融", "投资及资产管理"])
        profile = build_company_info(self.mcp.stock_details.return_value, {}, ticker="06030.HK", company="中信证券")
        self.assertEqual(profile["profile"]["industry_levels"], evidence["industry_levels"])
        self.assertEqual(profile["profile"]["main_business"], evidence["main_business"])

        # 下游使用模型结果，行业路径相同也可选择另一条流程。
        corporate = classify_security("06030.HK", "中信证券", mcp=self.mcp, model=self.model("corporate"))
        self.assertEqual(corporate["route"], "corporate")

    def test_invalid_decision_is_rejected(self):
        for route, reason in (("financial", "主营商业银行业务"), ("finance", "银行")):
            with self.subTest(route=route, reason=reason):
                with self.assertRaises(UnexpectedModelBehavior):
                    route_agent({}, model=self.model(route, reason))

    def test_method_conflicts_preserve_audit_evidence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for route, method in (("finance", "pe"), ("corporate", "pb")):
                with self.subTest(route=route, method=method):
                    with self.assertRaisesRegex(RoutingError, f"--method {method} .*{route}"):
                        classify_security("hk06030", "中信证券", run_dir=root, forced_method=method,
                                          mcp=self.mcp, model=self.model(route))
                    evidence = load_json(root / "route_evidence.json")
                    self.assertEqual(evidence["route"], route)
                    self.assertEqual(evidence["reason"], self.reason)

    def test_wrong_listing_cannot_be_substituted(self):
        with self.assertRaisesRegex(RoutingError, "精确匹配"):
            classify_security("600030.SH", "中信证券", mcp=self.mcp, model=self.model())
        with self.assertRaisesRegex(RoutingError, "市场参数"):
            classify_security("06030.HK", "中信证券", mcp=self.mcp, model=self.model(), declared_market="A")

    def test_cli_routes_tag_free_financial_inputs_through_certification(self):
        inputs, research, forecast = _synthetic_inputs_and_forecast()
        self.mcp.stock_details.return_value = {"data": [
            {"standardized_info": {"stock_full_code": "600036.SH"}, "industry_concepts": {"level1_industry": "银行"}},
        ]}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in (("inputs", inputs), ("research", research), ("forecast", forecast)):
                dump_json(root / f"pb_{name}.json", data)

            def classify(ticker, company, **kwargs):
                return classify_security(ticker, company, mcp=self.mcp, model=self.model(), **kwargs)

            with patch("valuation.cli._allocate_run_dir", return_value=(root, "routing")), patch(
                "valuation.routing.classify_security", side_effect=classify
            ):
                rc = main(["--ticker", "600036", "--name", "合成银行", "--method", "pb", "--rebuild-only"])
            self.assertEqual(rc, 0)
            state = load_state(root)
            self.assertEqual(state["route"], "finance")
            self.assertEqual(state["route_reason"], self.reason)
            self.assertFalse(state["dcf_enabled"])
            self.assertEqual(state["gates"]["certify"], "PASS")
            self.assertEqual(load_json(root / "pb_results.json")["valuation_status"], "forward_valued")
            self.assertTrue(load_json(artifacts_dir(root) / "certify.json")["pass"])
