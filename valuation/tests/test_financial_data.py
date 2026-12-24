from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from valuation.financial_data.fetch import decode_a
from valuation.financial_data.financial_agent import Extraction, merge_rows, supplement
from valuation.financial_data.statements import report_queries, select_rows
from valuation.financial_data.validate import model_questions
from valuation.shared.io import dump_json


def _row(year, values, *, source="利润表", code="sh600036", publish=None):
    return {
        "stockCode": code, "reportPeriod": f"{year}Q4", "type": "当年累计", "unit": "人民币-CNY",
        "reportDate": f"{year}-12-31", "publishDate": publish or f"{year + 1}-03-30",
        "indicators": [{"name": name, "value": value, "source": source} for name, value in values.items()],
    }


class FinancialDataTests(TestCase):
    def test_latest_disclosed_shares_can_be_used_for_a_later_forecast_period(self):
        from valuation.forecast.financial.equity import _roll_peer_forward_bvps
        from valuation.forecast.financial.financials import _periods

        rows = [{
            **_row(2026, {"营业收入": "100亿"}, code="sh600016", publish="2026-10-31"),
            "reportPeriod": "2026Q3", "reportDate": "2026-09-30",
        }]
        earlier_shares = {
            "period": "2026Q3", "field": "期末普通股股数", "value": "43782418502股",
            "report_date": "2026-06-30", "publish_date": "2026-08-29", "currency": "",
        }
        merge_rows(rows, [earlier_shares], "600016.SH")
        self.assertNotIn("reportPeriod", rows[-1])
        self.assertEqual(rows[-1]["reportDate"], "2026-06-30")
        annual, interim = _periods(rows, [], [(2026, "Q3", "2026-09-30")], "2026-12-22")
        self.assertIsNone(interim["ending_shares_m"])
        self.assertEqual(interim["forecast_share_reference"]["publish_date"], "2026-08-29")
        peer = _roll_peer_forward_bvps({
            "ticker": "600016.SH", "name": "民生银行", "latest_interim": interim,
            "historical_annual": [{"fiscal_year": 2025, "common_equity_yi": 5000, "ending_shares_m": 43000}],
            "consensus_forecast": {"2026": {"parent_net_profit_median_yi": 300}},
        }, 2026)
        self.assertTrue(peer["eligible"])
        self.assertAlmostEqual(peer["equity_roll"]["ending_common_shares_m"], 43782.418502)
        self.assertIn("披露日 2026-08-29", peer["note"])
        with self.assertRaisesRegex(ValueError, "实际财年截止日不同"):
            merge_rows(rows, [{**earlier_shares, "field": "营业收入", "value": "100亿"}], "600016.SH")

    def test_model_dependencies_allow_optional_gaps(self):
        rows = [
            _row(y, {"营业收入": "100亿", "营业成本": "60亿", "归母净利润": "12亿", "销售费用": "3亿",
                     "管理费用": "4亿", "息税前利润": "18亿", "利润总额": "15亿", "所得税费用": "3亿",
                     "基本每股收益": "0"})
            for y in range(2023, 2026)
        ]
        facts = decode_a(rows, ticker="600036", company="示例", as_of="2026-12-17")
        self.assertEqual(facts["income"]["EPS"], [0, 0, 0])
        self.assertEqual(facts["income"]["历史加权平均股本_百万股"], [None, None, None])
        self.assertEqual(facts["income"]["毛利"], [40, 40, 40])
        self.assertEqual(model_questions(facts, rows, dcf=False), {})
        self.assertEqual(set(model_questions(facts, rows, dcf=True)["2025A"]), {"资本开支", "折旧与摊销"})
        api = Mock()
        self.assertEqual(supplement(api, Path("."), ticker="600036", company="示例",
                                    as_of="2026-12-17", tasks={}), [])
        api.call.assert_not_called()

    def test_uses_verified_announcement_over_api_and_recomputes_gross_profit(self):
        rows = [_row(2025, {"营业收入": "100亿", "营业成本": "60亿"})]
        cells = {"cells": [{
            "field": "营业成本", "evidence_id": "part1", "report_date": "2025-12-31",
            "label": "营业成本", "quote": "营业成本 (5,500)",
            "raw": "(5,500)", "unit": "人民币百万元", "explanation": "合并利润表本期列",
            "expenses_shown_negative": True,
        }], "remaining": {}}
        api = Mock()
        api.call.return_value = [{
            "title": "示例2025年年度报告", "docId": "report", "chunkId": "part1",
            "businessTime": "2026-03-30", "locations": [{"page": 10}],
            "chunkText": "合并利润表 单位人民币百万元 2025年 营业成本 (5,500)",
        }]
        with TemporaryDirectory() as directory, patch("valuation.financial_data.financial_agent.StructuredStep") as step:
            step.return_value.run.return_value = Extraction.model_validate(cells)
            args = dict(ticker="600036", company="示例", as_of="2026-12-17",
                        tasks={"2025A": {"营业成本": "规则未解决差异"}}, model=object())
            extracted = supplement(api, Path(directory), **args)
            self.assertEqual(extracted, supplement(api, Path(directory), **args))
            step.return_value.run.assert_called_once()
            api.call.assert_called_once()
        merge_rows(rows, extracted, "600036")
        result = decode_a(rows, ticker="600036", company="示例", as_of="2026-12-17")
        self.assertEqual(result["income"]["营业成本"], [None, None, 55])
        self.assertEqual(result["income"]["毛利"], [None, None, 45])

    def test_year_queries_use_s1_and_exclude_rows_outside_cutoff_and_other_securities(self):
        self.assertIn("S1", {query["reportType"] for query in report_queries(2026)})
        self.assertNotIn("H1", {query["reportType"] for query in report_queries(2026)})
        valid = _row(2025, {})
        wrong_code = _row(2025, {}, code="sh600016")
        after_cutoff = _row(2025, {}, publish="2027-01-01")
        self.assertEqual(select_rows({"data": [valid, wrong_code, after_cutoff]}, "600036.SH", "2026-12-17"), [valid])

    def test_dcf_reuses_shared_statements(self):
        from valuation.financial_data.statements import attach_statements
        from valuation.methods.dcf.fetch import collect
        rows = [_row(2025, {"营业收入": "100亿", "购建固定资产等支付现金": "12亿", "折旧与摊销": "5亿"})]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            facts = decode_a(rows, ticker="600036", company="示例", as_of="2026-12-17")
            attach_statements(facts, rows, [], root)
            api = Mock()
            api.call.return_value = {}
            data = collect(facts, api, root / "logs" / "dcf")
            self.assertEqual(data["historical_cashflow"]["2025A"]["capex"], 12)
            self.assertEqual(data["historical_cashflow"]["2025A"]["da"], 5)
            self.assertNotIn("company_finance_search", [call.args[0] for call in api.call.call_args_list])

    def test_company_industry_does_not_skip_available_corporate_history(self):
        from valuation.financial_data.fetch import fetch_facts
        from valuation.corporate_stages import _check_financial_inputs

        with TemporaryDirectory() as directory:
            root = Path(directory)
            api = Mock()
            responses = {
                "company_finance_search": {"code": 0, "data": [
                    _row(y, {"营业总收入": "100亿元人民币"}, code="hk00005") for y in (2023, 2024, 2025)
                ]},
                "pricePerformance": {"data": []},
                "get_stock_details": {"data": [{
                    "standardized_info": {"stock_full_code": "hk00005"},
                    "industry_concepts": {"level1_industry": "金融业", "level2_industry": "银行"},
                }]},
            }
            api.call.side_effect = lambda tool, args: responses.get(tool, [])
            with patch("valuation.financial_data.disclosure_agent.supplement", return_value=[]):
                facts = fetch_facts(root, ticker="hk00005", company="示例", mcp=api)
            self.assertEqual(facts["company_info"]["profile"]["industry_levels"], ["金融业", "银行"])
            self.assertTrue(facts["model_gaps"])
            self.assertGreaterEqual(api.call.call_count, 3)
            dump_json(root / "facts.json", facts)
            state = {"completed": ["historical_financials"]}
            _check_financial_inputs(root, state)
            self.assertEqual(state["skipped_financial_stages"], ["peer_valuation", "dcf"])

    def test_missing_historical_revenue_publishes_partial_result(self):
        from valuation.batch.runner import verified_result
        from valuation.workflow import _advance

        with TemporaryDirectory() as directory:
            batch = Path(directory).resolve()
            run = batch / "case"
            facts = decode_a([_row(2025, {"营业收入": "100亿"})],
                             ticker="600036", company="示例", as_of="2026-12-17")
            facts["financial_data_version"] = 1
            dump_json(run / "facts.json", facts)
            from valuation.shared.state import ITEM_STORE_VERSION
            state = {"route": "corporate", "ticker": "600036", "company": "示例", "completed": ["historical_financials"], "item_store_version": ITEM_STORE_VERSION}
            self.assertEqual(_advance(run, state), 0)
            result = verified_result(batch, run, "600036")
            self.assertEqual(result["status"], "insufficient_data")
            self.assertEqual(result["upside"], None)
            self.assertNotIn("segment_split", state["completed"])
