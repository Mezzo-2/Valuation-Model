"""v1.3 复核里会改变每股价值的边界。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from valuation.financial_data.common_equity import resolve_common_equity, resolve_common_profit, resolve_ending_shares
from valuation.financial_data.foreign import attach_market, fallback_total_shares, merge_market_quote
from valuation.financial_data.latest import select_fields
from valuation.financial_data.validate import financial_questions
from valuation.forecast.financial.earnings import Card, forecast_lines
from valuation.forecast.financial.equity import (
    _disclosed_dividend,
    _roll_peer_forward_bvps,
    _selected_dividends,
    cash_dividend,
    resolve_forecast_shares,
    roll_common_equity_year,
)
from valuation.forecast.financial.financials import _build_report_date_queries, _periods
from valuation.methods.pb.calculate import calculate_pb, trading_multiple_basis
from valuation.report.research_dossier.analyst_agent import AnalystDeps, _body_instructions, format_pack
from valuation.report.workbook.financial_sheets import build_pb_workbook
from valuation.report.workbook.pb_checks import _ExcelEvaluator, certify_pb_workbook
from valuation.report.workbook.pb_checks import recalc_gap
from valuation.research.events import _query, merge_events
from valuation.research.repair import StructuredStep
from valuation.routing import classify_security
from valuation.shared.io import dump_json
from valuation.tests.test_pb_valuation import _synthetic_inputs_and_forecast


def _roll(**overrides):
    values = dict(
        begin_equity_yi=9500, full_year_profit_yi=1000, dividends_yi=300,
        oci_yi=20, other_equity_yi=500, ending_shares_m=22000, fiscal_year=2026,
    )
    values.update(overrides)
    return roll_common_equity_year(**values)


class LatestBalanceTests(unittest.TestCase):
    def test_fields_keep_their_own_dates_and_explicit_zero(self):
        periods = [
            {"period_label": "2025A", "report_date": "2025-12-31", "publish_date": "2026-03-20",
             "common_equity_yi": 9500, "ending_shares_m": 20000, "float_shares_m": 18000},
            {"period_label": "2026H1", "report_date": "2026-06-30", "publish_date": "2026-08-20",
             "ending_shares_m": 21000, "float_shares_m": 19000},
            {"period_label": "2026Q3", "report_date": "2026-09-30", "publish_date": "2026-10-30",
             "common_equity_yi": 11000},
            {"period_label": "2026Q4", "report_date": "2026-12-31", "publish_date": "2027-03-01",
             "common_equity_yi": 99999},
        ]
        picked = select_fields(periods, as_of="2026-12-15")
        self.assertEqual(picked["values"]["common_equity_yi"], 11000)
        self.assertEqual(picked["dates"]["common_equity_yi"], "2026-09-30")
        self.assertEqual(picked["values"]["float_shares_m"], 19000)
        self.assertEqual(picked["dates"]["float_shares_m"], "2026-06-30")
        self.assertEqual(picked["values"]["ending_shares_m"], 21000)
        without_interim = [periods[0]]
        fallen = select_fields(without_interim, as_of="2026-12-15")
        self.assertEqual(fallen["values"]["common_equity_yi"], 9500)
        zero = select_fields([
            {"report_date": "2025-12-31", "publish_date": "2026-03-20", "common_equity_yi": 9500},
            {"report_date": "2026-09-30", "publish_date": "2026-10-30", "common_equity_yi": 0},
        ], as_of="2026-12-15")
        self.assertEqual(zero["values"]["common_equity_yi"], 0)
        undated = select_fields([
            {"report_date": "2026-09-30", "common_equity_yi": 11000},
        ], as_of="2026-12-15", require_public_date=True)
        self.assertNotIn("common_equity_yi", undated["values"])

    def test_same_day_correction_beats_the_original(self):
        picked = select_fields([
            {"report_date": "2026-09-30", "publish_date": "2026-10-30", "record_kind": "actual", "common_equity_yi": 10000},
            {"report_date": "2026-09-30", "publish_date": "2026-11-02", "record_kind": "correction", "common_equity_yi": 10510},
        ], as_of="2026-12-15")
        self.assertEqual(picked["values"]["common_equity_yi"], 10510)

    def test_interim_queries_include_the_unpublished_years_latest_quarter(self):
        _, _, specs = _build_report_date_queries(2027, (12, 31), "2027-02-15")
        self.assertIn((2026, "Q3", "2026-09-30"), specs)
        self.assertNotIn((2027, "Q1", "2027-03-31"), specs)

    def test_current_shares_do_not_overwrite_an_older_period(self):
        rows = [
            {"reportDate": "2024-12-31", "publishDate": "2025-03-20", "indicators": [
                {"name": "归母股东权益", "value": 9000e8},
            ]},
            {"reportDate": "2025-12-31", "publishDate": "2026-03-20", "indicators": [
                {"name": "归母股东权益", "value": 9500e8},
                {"name": "期末普通股股数", "value": 22000 * 1_000_000},
            ]},
        ]
        annuals, _ = _periods(rows, [2024, 2025], [], "2026-12-15", fallback=23000)
        self.assertIsNone(annuals[0]["ending_shares_m"])
        self.assertAlmostEqual(annuals[1]["ending_shares_m"], 22000, places=4)

    def test_reference_shares_fill_years_when_no_period_discloses_them(self):
        rows = []
        for year, equity, bvps in ((2023, 8990.11, 49.37), (2024, 9286.0, 50.99), (2025, 10004.19, 55.25)):
            rows.append({
                "reportDate": f"{year}-12-31",
                "publishDate": f"{year + 1}-03-20",
                "indicators": [
                    {"name": "归母股东权益", "value": equity * 1e8},
                    {"name": "每股净资产", "value": bvps},
                ],
            })
        annuals, _ = _periods(rows, [2023, 2024, 2025], [], "2026-12-18", fallback=18107.641995)
        self.assertEqual([row["period_label"] for row in annuals], ["2023A", "2024A", "2025A"])
        for row, bvps in zip(annuals, (49.37, 50.99, 55.25), strict=True):
            self.assertAlmostEqual(row["ending_shares_m"], 18107.641995, places=4)
            self.assertAlmostEqual(row["common_equity_yi"], bvps * 18107.641995 / 100.0, places=2)
            self.assertEqual(row["common_equity_tag"], "derived")

    def test_questions_use_the_latest_balance_and_ignore_operating_gaps_in_quarters(self):
        annuals = [{"fiscal_year": 2025, "period_label": "2025A", "report_date": "2025-12-31",
                    "operating_items": {}, "revenue_yi": None, "parent_net_profit_yi": None,
                    "ending_shares_m": 20000, "parent_equity_yi": 9500}]
        interim = {"period_label": "2026Q3", "report_date": "2026-09-30",
                   "ending_shares_m": 22000, "parent_equity_yi": 11000,
                   "other_equity_instruments_yi": 0, "common_net_profit_yi": 700}
        tasks = financial_questions(annuals, interim, "bank", [2025])
        self.assertIn("营业收入", tasks["2025A"])
        self.assertIn("其他权益工具", tasks["2025A"])
        self.assertNotIn("利息净收入", tasks.get("2025A", {}))
        self.assertNotIn("每股净资产", tasks.get("2026Q3", {}))
        self.assertNotIn("期末普通股股数", tasks.get("2026Q3", {}))


class QuoteAndEquityTests(unittest.TestCase):
    def test_same_name_us_listing_does_not_replace_the_hk_quote(self):
        from valuation.forecast.financial.financials import index_listing_quotes
        from valuation.financial_data.statements import canonical_code

        rows = [
            {"standardized_info": {"stockFullCode": "usHSBC", "stockCode": "HSBC", "currency": "USD", "stockShortName": "汇丰控股"},
             "regular_market": {"latestPrice": 70}, "market_value": {"totalShare": 1}},
            {"standardized_info": {"stockFullCode": "hk00005", "stockCode": "00005", "currency": "HKD", "stockShortName": "汇丰控股"},
             "regular_market": {"latestPrice": 120}, "market_value": {"totalShare": 18000000000}},
        ]
        by_canonical, by_code6 = index_listing_quotes(rows)
        picked = by_canonical[canonical_code("00005.HK")]
        self.assertEqual(picked["price"], 120)
        self.assertEqual(picked["currency"], "HKD")
        self.assertNotIn("HSBC", by_code6)

    def test_missing_total_shares_keeps_price_float_and_date(self):
        existing = {"流通股本_百万股": 12, "快照日期": "2026-12-01"}
        quote = {
            "standardized_info": {"snapshotDate": "2026-12-15"},
            "regular_market": {"latestPrice": 40},
            "market_value": {"floatShare": 12000000},
        }
        merged = merge_market_quote(existing, quote)
        self.assertEqual(merged["当前股价"], 40)
        self.assertEqual(merged["流通股本_百万股"], 12)
        self.assertEqual(merged["快照日期"], "2026-12-15")
        self.assertNotIn("当前总股本_百万股", merged)
        filled = merge_market_quote(merged, {"market_value": {"totalShare": 21000000}})
        self.assertEqual(filled["当前总股本_百万股"], 21)
        self.assertEqual(filled["流通股本_百万股"], 12)
        self.assertEqual(filled["快照日期"], "2026-12-15")
        reverted = fallback_total_shares(
            {key: value for key, value in filled.items() if key != "当前总股本_百万股"}, 20, "2025-12-31",
        )
        self.assertEqual(reverted["当前总股本_百万股"], 20)
        self.assertEqual(reverted["总股本回退日"], "2025-12-31")
        self.assertEqual(reverted["流通股本_百万股"], 12)
        cleared = dict(reverted)
        cleared.pop("流通股本_百万股")
        self.assertEqual(cleared["当前股价"], 40)
        self.assertEqual(cleared["当前总股本_百万股"], 20)

    def test_attach_market_does_not_drop_sibling_fields(self):
        facts = {
            "ticker": "00001.HK", "company": "样例", "notes": {},
            "market": {"流通股本_百万股": 12, "快照日期": "2026-12-01"},
        }
        price = {"data": [{
            "standardized_info": {"stockFullCode": "00001.HK", "snapshotDate": "2026-12-15", "currency": "HKD"},
            "regular_market": {"latestPrice": 40},
            "market_value": {"floatShare": 12000000},
        }]}
        attach_market(facts, price, {})
        self.assertEqual(facts["market"]["当前股价"], 40)
        self.assertEqual(facts["market"]["流通股本_百万股"], 12)
        self.assertEqual(facts["market"]["快照日期"], "2026-12-15")
        self.assertNotIn("当前总股本_百万股", facts["market"])

    def test_missing_other_equity_uses_bvps_and_unknown_par_is_not_shares(self):
        equity, tag, basis = resolve_common_equity(
            parent_equity_yi=11000, other_equity_yi=None, disclosed_bvps=50, shares_m=20000,
        )
        self.assertEqual((equity, tag), (10000, "derived"))
        self.assertIn("1000.00", basis)
        confirmed, confirmed_tag, _ = resolve_common_equity(
            parent_equity_yi=11000, other_equity_yi=0, disclosed_bvps=50, shares_m=20000,
        )
        self.assertEqual((confirmed, confirmed_tag), (11000, "actual"))
        missing, missing_tag, _ = resolve_common_equity(
            parent_equity_yi=11000, other_equity_yi=None, disclosed_bvps=None, shares_m=20000,
        )
        self.assertEqual((missing, missing_tag), (None, "missing"))
        profit, _, profit_tag, _ = resolve_common_profit(
            disclosed_yi=None, parent_yi=1000, other_equity_yi=None, basic_eps=4.75, shares_m=20000,
        )
        self.assertEqual(profit_tag, "derived")
        self.assertAlmostEqual(profit, 950, places=2)
        shares, share_basis = resolve_ending_shares(None, 252.2, None)
        self.assertIsNone(shares)
        self.assertEqual(share_basis, "")
        converted, _ = resolve_ending_shares(None, 252.2, None, par_value_yuan=1)
        self.assertAlmostEqual(converted, 25220, places=4)


class EquityRollTests(unittest.TestCase):
    def test_interim_bridge_matches_the_full_year_identity(self):
        bridged = _roll(
            latest_equity_yi=10510, latest_profit_yi=700, latest_dividends_yi=200,
            latest_oci_yi=10, latest_other_yi=500,
        )
        annual = _roll()
        self.assertAlmostEqual(bridged["ending_common_equity_yi"], 10720, places=4)
        self.assertAlmostEqual(annual["ending_common_equity_yi"], 10720, places=4)
        self.assertAlmostEqual(bridged["begin_common_equity_yi"], 9500, places=4)
        self.assertAlmostEqual(bridged["bvps"], 48.7273, places=4)
        self.assertAlmostEqual(bridged["bvps"] * 0.8, 38.98, places=2)
        partial = _roll(latest_equity_yi=10510)
        self.assertAlmostEqual(partial["ending_common_equity_yi"], 10720, places=4)
        self.assertIn("无法拆分", partial["balance_note"])

    def test_later_quote_shares_do_not_invent_equity(self):
        shares, basis, gap = resolve_forecast_shares(
            annual_shares=20000, annual_date="2025-12-31",
            interim_shares=22000, interim_date="2026-09-30",
            quote_shares=23000, quote_date="2026-12-15",
        )
        self.assertEqual((shares, gap), (23000, 1000))
        self.assertIn("未把未核实的差额计入权益", basis)
        row = _roll(ending_shares_m=shares)
        self.assertAlmostEqual(row["ending_common_equity_yi"], 10720, places=4)

    def test_peer_rolls_every_year_with_that_years_consensus(self):
        peer = {
            "ticker": "601398.SH", "name": "同业",
            "historical_annual": [{
                "fiscal_year": 2025, "period_label": "2025A", "common_equity_yi": 9500,
                "ending_shares_m": 20000, "parent_net_profit_yi": 950, "common_net_profit_yi": 950,
            }],
            "consensus_forecast": {
                "2026": {"parent_net_profit_median_yi": 950, "institution_count": 3},
                "2027": {"parent_net_profit_median_yi": 950, "institution_count": 3},
            },
            "market": {"price": 40, "total_shares_m": 20000, "valuation_date": "2027-02-15"},
        }
        rolled = _roll_peer_forward_bvps(peer, 2027, "bank")
        self.assertAlmostEqual(rolled["equity_roll"]["by_year"]["2026E"], 10165, places=2)
        self.assertAlmostEqual(rolled["equity_roll"]["by_year"]["2027E"], 10830, places=2)
        self.assertAlmostEqual(rolled["forward_bvps"], 54.15, places=4)
        peer["consensus_forecast"].pop("2026")
        blocked = _roll_peer_forward_bvps(peer, 2027, "bank")
        self.assertIn("2026E", blocked["excluded_reason"])
        self.assertIsNone(blocked["forward_bvps"])

    def test_interim_names_share_one_scheme_and_payment_is_not_deducted_twice(self):
        shares = 20000
        for title in ("中期利润分配", "半年度利润分配"):
            disclosed, interim, _ = _disclosed_dividend([
                {"event_id": "D1", "title": title, "dividend_per_share_yuan": 0.5},
            ], shares)
            amount, _, basis, _ = cash_dividend(
                model_profit=997.5, payout=0.30, disclosed_yi=disclosed, interim=interim,
            )
            self.assertAlmostEqual(amount, 299.25, places=2)
            self.assertIn("未覆盖", basis)
        events, _ = merge_events([
            {"title": "中期利润分配", "snippet": "每股派发现金红利0.5元", "date": "2026-08-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
            {"title": "半年度利润分配", "snippet": "每股派发现金红利0.5元", "date": "2026-08-02",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
        ], valuation_date="2026-12-15", start_dt="2025-12-15", latest_report_date="", target_fy=2026)
        self.assertEqual(len(events), 1)
        separate, _ = merge_events([
            {"title": "中期利润分配", "snippet": "每股派发现金红利0.5元", "date": "2026-08-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
            {"title": "末期利润分配", "snippet": "每股派发现金红利0.3元", "date": "2026-08-02",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
            {"title": "2025年度利润分配", "snippet": "每股派发现金红利0.5元", "date": "2026-06-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
        ], valuation_date="2026-12-15", start_dt="2025-12-15", latest_report_date="2026-10-30", target_fy=2026)
        self.assertEqual(len(separate), 3)
        self.assertIn(2025, [event["applicable_fiscal_year"] for event in separate])
        booked, _ = merge_events([
            {"title": "中期利润分配", "snippet": "每股派发现金红利0.5元", "date": "2026-08-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
        ], valuation_date="2026-12-15", start_dt="2025-12-15", latest_report_date="2026-10-30", target_fy=2026)
        self.assertEqual(booked[0]["in_baseline"], "actual_reflected")
        self.assertEqual(_selected_dividends(booked, 2026), [])


class OutputAndResearchTests(unittest.TestCase):
    def test_summary_uses_recomputed_bvps_and_blank_pairs_fail(self):
        inputs, research, forecast = _synthetic_inputs_and_forecast()
        inputs["latest_interim"] = None
        inputs["historical_annual"][-1]["disclosed_bvps"] = None
        inputs["historical_annual"][-1]["common_bvps"] = 47.5
        results = calculate_pb(inputs, forecast)
        self.assertAlmostEqual(results["actual"]["actual_pb"], 40 / 47.5, places=6)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, payload in (
                ("pb_inputs.json", inputs), ("pb_research.json", research),
                ("pb_results.json", results),
            ):
                dump_json(root / name, payload)
            dump_json(root / "pb_forecast.json", forecast)
            path = build_pb_workbook(root)
            wb = load_workbook(path)
            row = next(cell.row for cell in wb["总结"]["A"] if cell.value == "当期普通股P/B")
            self.assertAlmostEqual(_ExcelEvaluator(wb).eval_cell("总结", f"B{row}"), 40 / 47.5, places=5)
            self.assertTrue(certify_pb_workbook(root, path)["pass"])
            annual = inputs["historical_annual"][-1]
            annual.update(common_bvps=None, common_equity_yi=None, ending_shares_m=None, disclosed_bvps=None)
            blank = calculate_pb(inputs, forecast)
            dump_json(root / "pb_inputs.json", inputs)
            dump_json(root / "pb_results.json", blank)
            blank_path = build_pb_workbook(root)
            report = certify_pb_workbook(root, blank_path)
        self.assertFalse(report["pass"])
        self.assertTrue(any("双方都为空" in item for item in report["calc_fails"]))
        self.assertEqual(recalc_gap(None, "-", required=True), "预期应有数，双方都为空")
        self.assertIsNone(recalc_gap(None, "-"))

    def test_pb_prompt_does_not_require_eps_or_target_pe(self):
        snapshot = {
            "business_type": "financial", "method": "pb", "company": "合成银行", "ticker": "600036.SH",
            "forecast_periods": ["2026E", "2027E", "2028E"],
            "display": {"rating": "观察", "target_price": 38.98, "target_pb": 0.8, "bvps": 48.7273},
            "valuation": {},
        }
        deps = AnalystDeps(company="合成银行", ticker="600036.SH", snapshot=snapshot, spec={}, pack_text="", run_dir=None)
        text = _body_instructions(deps)
        self.assertIn("38.98", text)
        self.assertNotIn("预测首年 EPS", text)
        self.assertNotIn("目标PE ", text)
        pack = format_pack(snapshot, {"facts": {}})
        self.assertNotIn("预测首年EPS", pack)

    def test_traditional_insurance_matches_the_requested_security(self):
        payload = {"data": [
            {"standardized_info": {"stockFullCode": "00005.HK"},
             "industry_concepts": {"level1_industry": "銀行"}},
            {"standardized_info": {"stockFullCode": "02318.HK"},
             "industry_concepts": {"level1_industry": "保險"}},
        ]}
        with patch("valuation.comein.comein.ComeinClient") as client:
            client.return_value.__enter__.return_value.stock_details.return_value = payload
            evidence = classify_security("02318.HK", "中国平安")
        self.assertEqual(evidence["industry"]["sector"], "insurance")

    def test_hang_seng_asset_management_bucket_still_recognizes_a_broker(self):
        from valuation.financial_data.fetch import supported_financial_sector

        labels = {"level2_industry": "其他金融", "level3_industry": "投资及资产管理"}
        self.assertIsNone(supported_financial_sector(labels))
        self.assertEqual(supported_financial_sector({**labels, "concepts": "中资券商股", "company_name": "中信证券"}), "broker")

    def test_fx_and_trading_unit_apply_once(self):
        factor, gap = trading_multiple_basis({
            "reporting_currency": "CNY", "trading_currency": "HKD",
            "shares_per_trading_unit": 10, "reporting_to_trading_fx": 0.9,
        })
        self.assertEqual(gap, "")
        self.assertAlmostEqual(50 * factor, 450, places=4)
        _, missing = trading_multiple_basis({
            "reporting_currency": "CNY", "trading_currency": "HKD", "shares_per_trading_unit": 10,
        })
        self.assertIn("汇率", missing)

    def test_one_item_gap_does_not_block_the_next_and_history_enters_the_prompt(self):
        inputs = {"security": {"company": "合成银行", "sector": "bank", "ticker": "600036.SH"},
                  "valuation_date": "2026-12-15"}
        history = {
            "gaps": [], "years": [2026, 2027, 2028], "annual_count": 3, "interim_reference": None,
            "lines": [
                {"name": "手续费及佣金净收入", "kind": "收入", "actual": [1234.56, 1234.56, 1234.56]},
                {"name": "利息净收入", "kind": "收入", "actual": [1234.56, 1234.56, 1234.56]},
            ],
        }
        research = {"events": [{
            "event_id": "E2", "event_date": "2026-10-30", "category": "operating",
            "title": "利息净收入", "verified_facts": "净息差下降",
        }], "quantified_adjustments": []}
        prompts = []

        def run(step, agent, prompt):
            prompts.append(prompt)
            return Card(evidence=["历史"], assumptions=[
                {"year": year, "method": "金额", "value": 100, "reason": "根据已披露历史数据推导"}
                for year in history["years"]
            ])

        with tempfile.TemporaryDirectory() as tmp, patch.object(StructuredStep, "run", run):
            root = Path(tmp)
            first = forecast_lines(inputs, history, research, root)
            self.assertEqual(len(prompts), 2)
            self.assertIn("1234.56", prompts[0])
            self.assertEqual([line["name"] for line in first["lines"]], ["手续费及佣金净收入", "利息净收入"])
            self.assertFalse(first["gaps"])
            fee = next(line for line in first["lines"] if line["name"].startswith("手续费"))
            self.assertEqual(len(fee["values"]), 3)
            for line in history["lines"]:
                line["actual"] = [4321.65, 4321.65, 4321.65]
            forecast_lines(inputs, history, research, root)
        self.assertGreater(len(prompts), 1)
        self.assertIn("4321.65", prompts[-1])
        self.assertNotIn("1234.56", prompts[-1])

    def test_empty_search_is_not_reused(self):
        client = Mock()
        client.call.side_effect = [{"hits": []}, {"hits": [1]}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = client, "announcement", {"query": "息差"}, root, "q-empty"
            self.assertEqual(_query(*args, "2026-12-15"), {"hits": []})
            self.assertEqual(_query(*args, "2026-12-15"), {"hits": [1]})
        self.assertEqual(client.call.call_count, 2)
