"""独立 P/B 估值流程单测与端到端回归测试。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from valuation.batch.runner import verified_result
from valuation.methods.pb.calculate import calculate_pb, compute_bvps, percentile_inc
from valuation.forecast.financial.financials import (
    normalize_period_common_equity,
    parse_profit_forecast_records,
)
from valuation.report.financial import write_pb_dossier, write_pb_snapshot
from valuation.research.financial_events import run_pb_research
from valuation.routing import RoutingError, classify_from_detail_row, classify_security
from valuation.forecast.financial.schema import SCHEMA_VERSION, tagged_value
from valuation.report.workbook.financial_certify import _ExcelEvaluator, certify_pb_workbook
from valuation.report.workbook.financial import (
    PB_SHEET_ORDER,
    build_pb_workbook,
)
from valuation.financial_stages import rebuild_pb
from valuation.shared.io import dump_json
from valuation.shared.state import load_state, new_state, save_state


def _synthetic_inputs_and_forecast() -> tuple[dict, dict, dict]:
    """构造与《P-B估值独立实施方案》第 7 节完全一致的合成用例。"""
    inputs = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": "2026-12-15",
        "target_fiscal_year": 2026,
        "forecast_years": [2026, 2027, 2028],
        "security": {
            "ticker": "600036.SH",
            "canonical_code": "600036.SH",
            "code6": "600036",
            "company": "合成银行",
            "matched_name": "合成银行",
            "market_type": "A",
            "sector": "bank",
            "subsector": "joint_stock_bank",
            "sw_industry": "银行 / 股份制银行",
        },
        "market": {
            "full_code": "600036.SH",
            "code6": "600036",
            "name": "合成银行",
            "price": 40.0,
            "valuation_date": "2026-12-15",
            "quote_time": "2026-12-15 15:00:00",
            "currency": "CNY",
            "total_shares_m": 20000.0,
            "mcap_yi": 8000.0,
            "quote_pb": 0.80,
            "quote_bvps": 50.0,
        },
        "historical_annual": [
            {
                "fiscal_year": 2023, "period_label": "2023A", "report_date": "2023-12-31",
                "revenue_yi": 3000.0, "net_profit_yi": 900.0, "parent_net_profit_yi": 900.0,
                "non_common_distribution_yi": 50.0, "common_net_profit_yi": 850.0,
                "total_equity_yi": 9500.0, "minority_equity_yi": 100.0, "parent_equity_yi": 9400.0,
                "other_equity_instruments_yi": 1000.0, "common_equity_yi": 8400.0,
                "ending_shares_m": 20000.0, "disclosed_bvps": 42.0, "recomputed_bvps": 42.0,
                "common_bvps": 42.0, "basic_eps": 4.25, "roe": 0.11, "oci_yi": 10.0,
            },
            {
                "fiscal_year": 2024, "period_label": "2024A", "report_date": "2024-12-31",
                "revenue_yi": 3100.0, "net_profit_yi": 950.0, "parent_net_profit_yi": 950.0,
                "non_common_distribution_yi": 50.0, "common_net_profit_yi": 900.0,
                "total_equity_yi": 10100.0, "minority_equity_yi": 100.0, "parent_equity_yi": 10000.0,
                "other_equity_instruments_yi": 1000.0, "common_equity_yi": 9000.0,
                "ending_shares_m": 20000.0, "disclosed_bvps": 45.0, "recomputed_bvps": 45.0,
                "common_bvps": 45.0, "basic_eps": 4.50, "roe": 0.105, "oci_yi": 15.0,
            },
            {
                "fiscal_year": 2025, "period_label": "2025A", "report_date": "2025-12-31",
                "revenue_yi": 3200.0, "net_profit_yi": 1000.0, "parent_net_profit_yi": 1000.0,
                "non_common_distribution_yi": 50.0, "common_net_profit_yi": 950.0,
                "total_equity_yi": 10600.0, "minority_equity_yi": 100.0, "parent_equity_yi": 10500.0,
                "other_equity_instruments_yi": 1000.0, "common_equity_yi": 9500.0,
                "ending_shares_m": 20000.0, "disclosed_bvps": 47.5, "recomputed_bvps": 47.5,
                "common_bvps": 47.5, "basic_eps": 4.75, "roe": 0.102, "oci_yi": 12.0,
            },
        ],
        "latest_interim": {
            "fiscal_year": 2026, "report_type": "Q3", "period_label": "2026Q3",
            "report_date": "2026-09-30", "publish_date": "2026-10-30",
            "parent_equity_yi": 11000.0, "other_equity_instruments_yi": 1000.0,
            "common_equity_yi": 10000.0, "common_equity_tag": "derived",
            "common_equity_basis": "归母权益减去其他权益工具",
            "common_net_profit_yi": 700.0, "common_net_profit_tag": "actual",
            "ending_shares_m": 20000.0, "disclosed_bvps": 50.0, "common_bvps": 50.0,
            "common_bvps_tag": "actual",
        },
        "consensus_forecast": {},
        "peers": [],
        "data_gaps": [],
    }
    research = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": "2026-12-15",
        "search_window_start": "2025-12-15",
        "target_fiscal_year": 2026,
        "security": {"ticker": "600036.SH", "company": "合成银行", "sector": "bank"},
        "retrieval_status": "ok",
        "retrieval_errors": [],
        "excluded_after_valuation_date_count": 0,
        "events": [],
        "quantified_adjustments": [],
        "qualitative_risks": [],
        "research_gaps": [],
    }
    forecast = {
        "schema_version": SCHEMA_VERSION,
        "valuation_date": "2026-12-15",
        "target_fiscal_year": 2026,
        "forecast_years": [2026, 2027, 2028],
        "starting_point": {
            "period_label": "2025A",
            "report_date": "2025-12-31",
            "fiscal_year": 2025,
            "is_full_year": True,
            "report_type": "A",
            "common_equity_yi": tagged_value(9500.0, "actual"),
            "ytd_common_profit_yi": tagged_value(0.0, "estimated"),
        },
        "yearly_forecast": {
            "2026": {
                "fiscal_year": 2026,
                "consensus_net_profit_yi": tagged_value(1050.0, "actual"),
                "non_common_profit_adjustment_yi": tagged_value(-50.0, "derived"),
                "event_profit_adjustment_yi": tagged_value(0.0, "estimated"),
                "model_common_net_profit_yi": tagged_value(1000.0, "derived"),
                "common_dividends_yi": tagged_value(40.0, "estimated"),
                "common_oci_yi": tagged_value(20.0, "estimated"),
                "other_equity_changes_yi": tagged_value(-10.0, "estimated"),
                "ending_common_shares_m": tagged_value(20000.0, "estimated"),
            },
            "2027": {
                "fiscal_year": 2027,
                "consensus_net_profit_yi": tagged_value(1100.0, "actual"),
                "non_common_profit_adjustment_yi": tagged_value(-50.0, "derived"),
                "event_profit_adjustment_yi": tagged_value(0.0, "estimated"),
                "model_common_net_profit_yi": tagged_value(1050.0, "derived"),
                "common_dividends_yi": tagged_value(315.0, "estimated"),
                "common_oci_yi": tagged_value(0.0, "estimated"),
                "other_equity_changes_yi": tagged_value(0.0, "estimated"),
                "ending_common_shares_m": tagged_value(20000.0, "estimated"),
            },
            "2028": {
                "fiscal_year": 2028,
                "consensus_net_profit_yi": tagged_value(1150.0, "actual"),
                "non_common_profit_adjustment_yi": tagged_value(-50.0, "derived"),
                "event_profit_adjustment_yi": tagged_value(0.0, "estimated"),
                "model_common_net_profit_yi": tagged_value(1100.0, "derived"),
                "common_dividends_yi": tagged_value(330.0, "estimated"),
                "common_oci_yi": tagged_value(0.0, "estimated"),
                "other_equity_changes_yi": tagged_value(0.0, "estimated"),
                "ending_common_shares_m": tagged_value(20000.0, "estimated"),
            },
        },
        "peers": [
            {
                "ticker": "601166.SH", "name": "同业甲", "subsector": "joint_stock_bank",
                "price": 7.0, "price_date": "2026-12-15", "actual_period": "2026Q3",
                "actual_bvps": 9.5, "target_fiscal_year": 2026, "forward_bvps": 10.0,
                "roe": 0.10, "eligible": True, "note": "合格同业",
            },
            {
                "ticker": "601998.SH", "name": "同业乙", "subsector": "joint_stock_bank",
                "price": 8.0, "price_date": "2026-12-15", "actual_period": "2026Q3",
                "actual_bvps": 9.6, "target_fiscal_year": 2026, "forward_bvps": 10.0,
                "roe": 0.11, "eligible": True, "note": "合格同业",
            },
            {
                "ticker": "000001.SZ", "name": "同业丙", "subsector": "joint_stock_bank",
                "price": 9.0, "price_date": "2026-12-15", "actual_period": "2026Q3",
                "actual_bvps": 9.8, "target_fiscal_year": 2026, "forward_bvps": 10.0,
                "roe": 0.12, "eligible": True, "note": "合格同业",
            },
        ],
        "target_pb_override": {"value": None, "basis": "", "event_refs": []},
    }
    from valuation.forecast.financial.earnings import consolidate, operating_history
    inputs["latest_interim"].update(revenue_yi=2400, parent_net_profit_yi=740)
    cards = operating_history(inputs)
    for line, values in zip(cards["lines"], ([3300, 3400, 3500], [2250, 2300, 2350])):
        line.update(values=values, evidence=["EVT-001"], assumptions=[
            dict(year=y, method="金额", value=x, reason="按完整财年金额预测，不把季报累计值加进首年")
            for y, x in zip(cards["years"], values)])
    forecast["operating"] = consolidate(cards, inputs)
    return inputs, research, forecast


class PbCalculationTests(unittest.TestCase):
    def test_synthetic_example_matches_spec_exactly(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        res = calculate_pb(inputs, forecast)
        self.assertEqual(res["valuation_status"], "forward_valued")
        self.assertAlmostEqual(res["actual"]["actual_pb"], 0.80, places=4)
        y1 = res["yearly_results"][0]
        self.assertAlmostEqual(y1["ending_common_equity_yi"], 10470.0, places=4)
        self.assertAlmostEqual(y1["bvps"], 52.35, places=4)
        self.assertEqual(y1["ytd_common_profit_yi"], 0.0)
        self.assertAlmostEqual(res["peers"]["p25"], 0.75, places=4)
        self.assertAlmostEqual(res["peers"]["p50"], 0.80, places=4)
        self.assertAlmostEqual(res["peers"]["p75"], 0.85, places=4)
        self.assertAlmostEqual(res["scenarios"]["bear"]["target_price"], 39.2625, places=4)
        self.assertAlmostEqual(res["scenarios"]["neutral"]["target_price"], 41.88, places=4)
        self.assertAlmostEqual(res["scenarios"]["bull"]["target_price"], 44.4975, places=4)
        self.assertAlmostEqual(res["scenarios"]["bear"]["upside"], -0.0184375, places=5)
        self.assertAlmostEqual(res["scenarios"]["neutral"]["upside"], 0.047, places=5)
        self.assertAlmostEqual(res["scenarios"]["bull"]["upside"], 0.1124375, places=5)

    def test_dropping_interim_does_not_change_annual_target(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        base = calculate_pb(inputs, forecast)
        inputs["latest_interim"] = None
        again = calculate_pb(inputs, forecast)
        self.assertAlmostEqual(base["summary"]["target_price"], again["summary"]["target_price"], places=4)
        self.assertAlmostEqual(base["yearly_results"][0]["ending_common_equity_yi"], 10470.0, places=4)
        self.assertNotEqual(base["actual"]["period"], again["actual"]["period"])

    def test_quarterly_card_cannot_be_reused(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        forecast["starting_point"]["is_full_year"] = False
        res = calculate_pb(inputs, forecast)
        self.assertEqual(res["valuation_status"], "actual_only")
        self.assertIsNone(res["summary"]["target_price"])

    def test_peer_fiscal_year_mismatch_and_negative_equity(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        # 让一家同业财年错位，一家同业 BVPS 为负 -> 核心池只剩 1 家 (<3)，应降级为 actual_only
        forecast["peers"][0]["target_fiscal_year"] = 2027
        forecast["peers"][1]["forward_bvps"] = -5.0
        res = calculate_pb(inputs, forecast)
        self.assertEqual(res["valuation_status"], "actual_only")
        self.assertEqual(res["peers"]["core_count"], 1)
        self.assertIsNotNone(res["actual"]["actual_pb"])
        self.assertIsNone(res["summary"]["target_price"])
        self.assertIn("错位", res["peers"]["candidates"][0]["exclusion_reason"])

    def test_override_multiple_preserves_percentile_spread(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        forecast["target_pb_override"] = {"value": 1.0, "basis": "高ROE溢价", "event_refs": ["EVT-001"]}
        res = calculate_pb(inputs, forecast)
        self.assertAlmostEqual(res["scenarios"]["neutral"]["target_pb"], 1.0, places=4)
        self.assertAlmostEqual(res["scenarios"]["bear"]["target_pb"], 1.0 * (0.75 / 0.80), places=4)
        self.assertAlmostEqual(res["scenarios"]["bull"]["target_pb"], 1.0 * (0.85 / 0.80), places=4)

    def test_missing_required_assumption_triggers_actual_only(self):
        inputs, _, forecast = _synthetic_inputs_and_forecast()
        forecast["yearly_forecast"]["2026"]["common_dividends_yi"] = tagged_value(None, "missing")
        res = calculate_pb(inputs, forecast)
        self.assertEqual(res["valuation_status"], "actual_only")
        self.assertIsNone(res["yearly_results"][0]["bvps"])
        self.assertIsNone(res["summary"]["target_price"])
        self.assertAlmostEqual(res["actual"]["actual_pb"], 0.80, places=4)


class PbNormalizationAndRoutingTests(unittest.TestCase):
    def test_other_equity_instruments_deducted_but_asset_investment_kept(self):
        # 招行 2026Q3 真实口径对照：归母权益 13819.86，权益端其他权益工具 1999.89 -> 普通股权益 11819.97
        merged = {
            "report_date": "2026-09-30",
            "publish_date": "2026-10-30",
            "indicators": {
                "归属于母公司所有者权益合计": {"name": "归属于母公司所有者权益合计", "raw": 13819.86e8, "source": "BS"},
                "其他权益工具": {"name": "其他权益工具", "raw": 1999.89e8, "source": "BS"},
                "实收资本(或股本)": {"name": "实收资本(或股本)", "raw": 252.20e8, "source": "BS"},
                "每股净资产": {"name": "每股净资产", "raw": 46.87, "source": "indicators"},
                "__asset__其他权益工具投资": {"name": "其他权益工具投资", "raw": 500.0e8, "source": "BS"},
            },
        }
        norm = normalize_period_common_equity(
            report_date="2026-09-30", period_label="2026Q3", merged_record=merged
        )
        self.assertAlmostEqual(norm["common_equity_yi"], 11819.97, places=2)
        self.assertIsNone(norm["ending_shares_m"])
        self.assertIsNone(norm["recomputed_bvps"])
        self.assertAlmostEqual(norm["common_bvps"], 46.87, places=2)
        self.assertTrue(norm["has_asset_other_equity_investment"])
        confirmed = {
            **merged,
            "indicators": {**merged["indicators"], "每股面值": {"name": "每股面值", "raw": 1, "source": "indicators"}},
        }
        with_par = normalize_period_common_equity(
            report_date="2026-09-30", period_label="2026Q3", merged_record=confirmed,
        )
        self.assertAlmostEqual(with_par["recomputed_bvps"], 46.8674, places=3)
        self.assertAlmostEqual(with_par["common_bvps"], 46.87, places=2)

    def test_profit_forecast_respects_valuation_date_cutoff_and_dedup(self):
        raw = {
            "data": [
                {"stockCode": "600036", "institutionName": "甲券商", "reportDate": "2026-10-01", "fiscalYear": "2026", "parentNetProfit": 1500e8},
                {"stockCode": "600036", "institutionName": "甲券商", "reportDate": "2026-11-15", "fiscalYear": "2026", "parentNetProfit": 1550e8},
                {"stockCode": "600036", "institutionName": "乙券商", "reportDate": "2026-12-20", "fiscalYear": "2026", "parentNetProfit": 9999e8},
            ]
        }
        parsed = parse_profit_forecast_records(raw, "600036", [2026], "2026-12-15")
        self.assertEqual(parsed["2026"]["institution_count"], 1)
        self.assertAlmostEqual(parsed["2026"]["parent_net_profit_median_yi"], 1550.0, places=2)

    def test_routing_classification_rules(self):
        bank = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "600036.SH", "stockShortName": "招商银行"},
             "industry_concepts": {"sw_level1": "银行", "sw_level2": "股份制银行"}},
            ticker="600036.SH", company="招商银行",
        )
        self.assertEqual((bank["business_type"], bank["industry"]["subsector"]), ("financial", "joint_stock_bank"))

        life = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "601628.SH", "stockShortName": "中国人寿"},
             "industry_concepts": {"sw_level1": "非银金融", "sw_level2": "保险"}},
            ticker="601628.SH", company="中国人寿",
        )
        self.assertEqual((life["business_type"], life["industry"]["subsector"]), ("financial", "life_insurance"))

        pingan = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "601318.SH", "stockShortName": "中国平安"},
             "industry_concepts": {"sw_level1": "非银金融", "sw_level2": "保险"}},
            ticker="601318.SH", company="中国平安",
        )
        self.assertEqual((pingan["business_type"], pingan["industry"]["subsector"]), ("financial", "comprehensive_insurance"))

        broker = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "600030.SH", "stockShortName": "中信证券"},
             "industry_concepts": {"sw_level1": "非银金融", "sw_level2": "证券"}},
            ticker="600030.SH", company="中信证券",
        )
        self.assertEqual((broker["business_type"], broker["industry"]["subsector"]), ("financial", "broker"))

        ambiguous = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "600001.SH", "stockShortName": "某金控"},
             "industry_concepts": {"sw_level1": "非银金融", "sw_level2": "多元金融"}},
            ticker="600001.SH", company="某金控",
        )
        self.assertEqual(ambiguous["business_type"], "pending")
        self.assertIsNotNone(ambiguous["industry"]["classification_gap"])

        luxshare = classify_from_detail_row(
            {"standardized_info": {"stockFullCode": "002475.SZ", "stockShortName": "立讯精密"},
             "industry_concepts": {"sw_level1": "电子", "sw_level2": "消费电子"}},
            ticker="002475.SZ", company="立讯精密",
        )
        self.assertEqual(luxshare["business_type"], "corporate")

        from unittest.mock import patch
        tencent = {"data": [{"standardized_info": {"stock_full_code": "00700.HK"},
                             "industry_concepts": {"level1_industry": "资讯科技", "level2_industry": "互联网"}}]}
        hsbc = {"data": [{"standardized_info": {"stock_full_code": "00005.HK"},
                          "industry_concepts": {"level1_industry": "金融业", "level2_industry": "银行"}}]}
        with patch("valuation.comein.comein.ComeinClient") as client:
            client.return_value.__enter__.return_value.stock_details.return_value = tencent
            hk = classify_security("00700.HK", "腾讯控股")
            client.return_value.__enter__.return_value.stock_details.return_value = hsbc
            bank_hk = classify_security("00005.HK", "汇丰控股")
        self.assertEqual(hk["business_type"], "corporate")
        self.assertEqual(bank_hk["business_type"], "financial")
        self.assertEqual(bank_hk["industry"]["sector"], "bank")
        with self.assertRaises(RoutingError):
            classify_security("600036.SH", "招商银行", declared_market="HK")


class PbWorkbookAndWorkflowTests(unittest.TestCase):
    def test_workbook_build_certify_recalc_and_edit_propagation(self):
        inputs, research, forecast = _synthetic_inputs_and_forecast()
        forecast["yearly_forecast"]["2026"]["common_dividends_yi"]["basis"] = "已核对分红公告及其权益确认期间。" * 5
        results = calculate_pb(inputs, forecast)
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            dump_json(run_dir / "pb_inputs.json", inputs)
            dump_json(run_dir / "pb_research.json", research)
            dump_json(run_dir / "pb_forecast.json", forecast)
            dump_json(run_dir / "pb_results.json", results)

            wb_path = build_pb_workbook(run_dir)
            report = certify_pb_workbook(run_dir, wb_path)
            self.assertTrue(report["pass"], report["calc_fails"])
            self.assertEqual(report["calc_fails"], [])
            self.assertEqual(report["format_fails"], [])

            # 验证 1：修改权益预测蓝色输入（将 2026E 股利从 40 改为 240），重算后 BVPS、目标价与总结同步变化
            wb = load_workbook(wb_path, data_only=False)
            self.assertEqual(wb.sheetnames, PB_SHEET_ORDER)
            ws_eq = wb["权益预测"]
            div_row = next(r for r in range(1, ws_eq.max_row + 1) if ws_eq.cell(r, 1).value == "减：全年普通股现金股利（亿元）")
            self.assertTrue(ws_eq[f"H{div_row}"].alignment.wrap_text)
            self.assertGreater(ws_eq.row_dimensions[div_row].height, 18)
            ws_eq[f"E{div_row}"] = 240.0
            ev = _ExcelEvaluator(wb)
            bvps_row = next(r for r in range(1, ws_eq.max_row + 1) if ws_eq.cell(r, 1).value == "普通股BVPS（元/股）")
            # 期末权益 10270，BVPS 51.35，中性目标价 41.08
            self.assertAlmostEqual(ev.eval_cell("权益预测", f"E{bvps_row}"), 51.35, places=4)
            ws_sum = wb["总结"]
            self.assertEqual(tuple(dim.width for dim in ws_sum.column_dimensions.values()),
                             (28, 12, 12, 12, 12, 3, 20, 10, 10, 10, 10))
            self.assertEqual(ws_sum["A1"].alignment.horizontal, "center")
            self.assertIsNone(ws_sum["B8"].border.bottom.style)
            tp_row = next(r for r in range(1, ws_sum.max_row + 1) if ws_sum.cell(r, 3).value == "中性目标价（元）")
            self.assertAlmostEqual(ev.eval_cell("总结", f"E{tp_row}"), 41.08, places=4)

            # 验证 2：删除必需假设（设为 "-"），目标价变为 "-" 而当期 P/B 仍保持 0.80
            ws_eq[f"E{div_row}"] = "-"
            ev2 = _ExcelEvaluator(wb)
            self.assertEqual(ev2.eval_cell("权益预测", f"E{bvps_row}"), "-")
            self.assertEqual(ev2.eval_cell("总结", f"E{tp_row}"), "-")
            pb_row = next(r for r in range(1, ws_sum.max_row + 1) if ws_sum.cell(r, 1).value == "当期普通股P/B")
            self.assertAlmostEqual(ev2.eval_cell("总结", f"B{pb_row}"), 0.80, places=4)

    def test_rebuild_only_and_batch_verified_result(self):
        inputs, research, forecast = _synthetic_inputs_and_forecast()
        with tempfile.TemporaryDirectory() as tmp:
            batch_dir = Path(tmp).resolve()
            run_dir = batch_dir / "runs" / "600036.SH"
            run_dir.mkdir(parents=True)
            dump_json(run_dir / "route_evidence.json", {"business_type": "financial"})
            dump_json(run_dir / "pb_inputs.json", inputs)
            dump_json(run_dir / "pb_research.json", research)
            dump_json(run_dir / "pb_forecast.json", forecast)
            state = new_state("test_pb", ticker="600036.SH", company="合成银行", dcf_enabled=False, business_type="financial")
            state["completed"] = ["route", "collect", "research", "forecast"]
            save_state(run_dir, state)

            # 首次本地 rebuild-only
            rc = rebuild_pb(run_dir, state)
            self.assertEqual(rc, 0)
            res = verified_result(batch_dir, run_dir, "600036.SH")
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["method"], "pb")
            self.assertEqual(res["valuation_status"], "forward_valued")

            # 删除必要预测假设后再次 rebuild-only -> batch 应识别为 insufficient_data
            forecast["yearly_forecast"]["2026"]["common_dividends_yi"] = tagged_value(None, "missing")
            dump_json(run_dir / "pb_forecast.json", forecast)
            rc2 = rebuild_pb(run_dir, load_state(run_dir))
            self.assertEqual(rc2, 0)
            res2 = verified_result(batch_dir, run_dir, "600036.SH")
            self.assertEqual(res2["status"], "insufficient_data")
            self.assertEqual(res2["valuation_status"], "actual_only")
            self.assertEqual(res2["rating"], "")

    def test_pb_workflow_never_imports_pe_or_dcf_modules(self):
        """解耦红线验收：在干净子进程运行 P/B 全量计算/出表/验表，严禁导入 PE/DCF/旧工作簿。"""
        code = """
import sys
import valuation.cli
import valuation.workflow
import valuation.financial_stages
import valuation.report.workbook.financial
import valuation.methods.pb.calculate
import valuation.forecast.financial.financials
import valuation.research.financial_events
import valuation.forecast.financial.equity
import valuation.report.financial

forbidden = (
    "valuation.methods.pe", "valuation.methods.dcf", "valuation.report.workbook.build",
)
loaded = [m for m in sys.modules if any(m == f or m.startswith(f + ".") for f in forbidden)]
assert not loaded, f"P/B 意外导入了旧流程模块: {loaded}"
print("ISOLATION_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("ISOLATION_OK", proc.stdout)

    def test_cli_rejects_pe_options_for_pb_method(self):
        proc = subprocess.run(
            [sys.executable, "-m", "valuation", "--ticker", "600036.SH", "--name", "招商银行", "--method", "pb", "--pe-only"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("不支持", proc.stderr)


if __name__ == "__main__":
    unittest.main()
