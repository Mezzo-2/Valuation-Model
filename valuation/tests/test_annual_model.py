"""年度预测、普通股估算、事件归并和共用逐项入口。"""
import unittest
from unittest.mock import patch

from valuation.financial_data.common_equity import accept_distribution_gap, implied_common_profit
from valuation.financial_data.fiscal import align_forecast_window, fiscal_period_ends, fiscal_year_of
from valuation.forecast.financial.equity import cash_dividend, roll_common_equity_year
from valuation.forecast.financial.financials import normalize_period_common_equity, normalize_quote_row
from valuation.forecast.financial.income_statement import roll_forecast
from valuation.methods.pb.calculate import _same_issuer
from valuation.research.events import _infer_status, merge_events
from valuation.research.items.runner import run_item
from valuation.routing import listing_market


class AnnualModelTests(unittest.TestCase):
    def test_listing_suffix_keeps_share_class(self):
        self.assertEqual(listing_market("BRK.B.US"), "US")
        self.assertEqual(listing_market("600036.SH"), "A")
        self.assertEqual(listing_market("03968.HK"), "HK")

    def test_forecast_window_marks_target_column(self):
        years, target = align_forecast_window("2026-12-15", 2025)
        self.assertEqual((years, target), ([2026, 2027, 2028], 2026))
        years, target = align_forecast_window("2027-02-15", 2025)
        self.assertEqual((years, target), ([2026, 2027, 2028], 2027))
        self.assertEqual(fiscal_year_of("2026-12-15", (6, 30)), 2027)
        years, target = align_forecast_window("2026-12-15", 2026, year_end=(6, 30))
        self.assertEqual((years, target), ([2027, 2028, 2029], 2027))
        self.assertEqual(fiscal_period_ends(2026)["A"], "2026-12-31")
        self.assertEqual(fiscal_period_ends(2026)["Q1"], "2026-03-31")
        june = fiscal_period_ends(2027, (6, 30))
        self.assertEqual((june["A"], june["Q3"], june["H1"], june["Q1"]),
                         ("2027-06-30", "2027-03-31", "2026-12-31", "2026-09-30"))

    def test_quote_reads_total_share_before_market_cap(self):
        row = normalize_quote_row({
            "standardized_info": {"stockFullCode": "600036.SH"},
            "regular_market": {"latestPrice": 40},
            "market_value": {"totalShare": 25219845601, "totalMarketValue": 1},
        })
        self.assertAlmostEqual(row["total_shares_m"], 25219.845601, places=4)
        self.assertEqual(row["total_shares_basis"], "行情总股本")

    def test_target_and_peer_share_eps_estimate(self):
        merged = {"indicators": {
            "归母净利润": {"raw": 1000e8},
            "其他权益工具": {"raw": 200e8},
            "基本每股收益": {"raw": 4.75},
            "期末普通股股数": {"raw": 20000 * 1_000_000},
        }}
        strict = normalize_period_common_equity(
            report_date="2025-12-31", period_label="2025A", merged_record=merged, strict_equity=True,
        )
        relaxed = normalize_period_common_equity(
            report_date="2025-12-31", period_label="2025A", merged_record=merged, strict_equity=False,
        )
        self.assertEqual(strict["common_net_profit_tag"], relaxed["common_net_profit_tag"])
        self.assertAlmostEqual(strict["common_net_profit_yi"], 950.0, places=2)
        self.assertTrue(accept_distribution_gap(1000, implied_common_profit(4.75, 20000)))

    def test_annual_roll_acceptance_numbers(self):
        row = roll_common_equity_year(
            begin_equity_yi=9500, full_year_profit_yi=1000, dividends_yi=300,
            oci_yi=20, other_equity_yi=-10, ending_shares_m=20000, fiscal_year=2026,
        )
        self.assertAlmostEqual(row["ending_common_equity_yi"], 10210, places=4)
        self.assertAlmostEqual(row["bvps"], 51.05, places=4)
        self.assertAlmostEqual(row["bvps"] * 0.8, 40.84, places=2)
        higher = roll_common_equity_year(
            begin_equity_yi=9500, full_year_profit_yi=1000, dividends_yi=400,
            oci_yi=20, other_equity_yi=-10, ending_shares_m=20000, fiscal_year=2026,
        )
        self.assertAlmostEqual(higher["bvps"] * 0.8, 40.44, places=2)

    def test_interim_dividend_does_not_stack_full_payout(self):
        amount, _tag, basis, _ratio = cash_dividend(model_profit=1000, payout=0.30, disclosed_yi=100, interim=True)
        self.assertAlmostEqual(amount, 300, places=4)
        self.assertIn("未覆盖", basis)
        full, tag, _, _ = cash_dividend(model_profit=1000, payout=0.30, disclosed_yi=100, interim=False)
        self.assertEqual((full, tag), (100, "actual"))

    def test_listed_tax_is_deducted_once(self):
        lines = [
            {"name": "利息净收入", "kind": "收入", "values": [100]},
            {"name": "所得税费用", "kind": "扣减", "values": [10]},
            {"name": "其他净扣减（含少数股东损益）", "kind": "扣减", "values": [20]},
        ]
        bridge = roll_forecast(lines, 0)
        self.assertEqual((bridge["tax_yi"], bridge["parent_net_profit_yi"]), (10, 70))

    def test_cross_listed_broker_is_not_an_independent_peer(self):
        peer = {"ticker": "06030.HK", "name": "中信证券H"}
        self.assertTrue(_same_issuer(peer, "中信证券", "600030"))
        self.assertFalse(_same_issuer({"ticker": "601166.SH", "name": "兴业银行"}, "中信证券", "600030"))

    def test_future_implementation_is_not_executed_and_fragments_merge(self):
        self.assertNotEqual(_infer_status("利润分配", "方案已获董事会通过，将于日后发布实施公告"), "executed")
        events, _ = merge_events([
            {"title": "中期利润分配", "snippet": "每股派发现金红利1.043元，将发布实施公告", "date": "2026-08-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
            {"title": "中期利润分配进展", "snippet": "每股派发现金红利1.043元", "date": "2026-09-01",
             "source_type": "announcement", "institution": "公司", "url": "", "pointer": None},
        ], valuation_date="2026-12-15", start_dt="2025-12-15", latest_report_date="", target_fy=2026)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "proposed")
        self.assertEqual(len(events[0]["timeline"]), 2)

    def test_four_items_use_the_same_runner(self):
        import tempfile
        from pathlib import Path

        seen = []

        def brief(request):
            seen.append(("brief", request["kind"], request["item_id"]))
            return {"item_id": request["item_id"], "sufficient": request["item_id"] != "fee", "questions": ["q"]}

        def forecast(request, brief_payload):
            seen.append(("forecast", request["kind"], request["item_id"]))
            return {"item_id": request["item_id"], "years": [2026, 2027, 2028], "assumptions": []}

        items = [
            ("corporate", "产品收入"),
            ("financial", "利息净收入"),
            ("financial", "保险服务收入"),
            ("financial", "经纪手续费净收入"),
            ("financial", "fee"),
        ]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "valuation.research.items.brief_agent.prepare", brief,
        ), patch("valuation.research.items.forecast_agent.prepare", forecast):
            root = Path(tmp)
            results = [
                run_item({"kind": kind, "item_id": name, "name": name, "run_dir": root})
                for kind, name in items
            ]
        self.assertEqual([item[1:] for item in seen if item[0] == "brief"], items)
        self.assertEqual(
            [item[2] for item in seen if item[0] == "forecast"],
            ["产品收入", "利息净收入", "保险服务收入", "经纪手续费净收入", "fee"],
        )
        self.assertEqual([row["status"] for row in results], ["ok", "ok", "ok", "ok", "ok"])

    def test_financial_brief_keeps_generic_events_and_rejects_other_lines(self):
        from valuation.research.items.brief_agent import prepare

        events = {
            "E1": ["2026-10-30", "经营分析", "三季度收入增长"],
            "E2": ["2026-10-30", "利息净收入", "净息差下降"],
        }
        fee = prepare({
            "kind": "financial", "item_id": "手续费及佣金净收入", "name": "手续费及佣金净收入", "events": events,
        })
        self.assertFalse(fee["sufficient"])
        self.assertEqual(fee["adopted"], [])
        self.assertEqual(fee["background"], ["E1", "E2"])
        self.assertTrue(fee["queries"])
        interest = prepare({
            "kind": "financial", "item_id": "利息净收入", "name": "利息净收入", "events": {"E2": events["E2"]},
        })
        self.assertTrue(interest["sufficient"])
        self.assertEqual(interest["adopted"], ["E2"])
        empty = prepare({
            "kind": "financial", "item_id": "手续费及佣金净收入", "name": "手续费及佣金净收入",
            "events": {"E2": events["E2"]},
        })
        self.assertFalse(empty["sufficient"])

    def test_unexplained_events_trigger_search_and_titles_are_not_enough(self):
        from valuation.research.events import announcement_excerpt
        from valuation.research.items.brief_agent import prepare

        row = {
            "title": "招商银行2025年度报告",
            "snippet": "",
            "chunkText": "附注深处 公允价值变动收益 2025年 -81.60 2024年 60.85",
            "date": "2026-03-28",
        }
        self.assertIn("公允价值变动收益", announcement_excerpt(row, "公允价值变动收益"))
        self.assertEqual(announcement_excerpt({"title": "只有标题", "snippet": "只有标题"}, "公允价值"), "")
        seen = []

        def search(payload):
            seen.append(payload["queries"])
            return [{
                "event_id": "SEARCH-001",
                "title": row["title"],
                "verified_facts": announcement_excerpt(row, "公允价值变动收益"),
                "event_date": "2026-03-28",
            }]

        brief = prepare({
            "kind": "financial", "item_id": "公允价值变动收益", "name": "公允价值变动收益",
            "company": "招商银行",
            "events": {"E1": ["2026-10-30", "经营分析", "三季度收入增长"]},
            "search": search,
            "annual_actual": [18.46, 60.85, -81.60],
        })
        self.assertTrue(seen)
        self.assertEqual(brief["adopted"], ["SEARCH-001"])
        self.assertIn("E1", brief["background"])
        self.assertTrue(brief["sufficient"])

    def test_cost_research_uses_the_same_runner(self):
        import tempfile
        from pathlib import Path

        def live(run_dir):
            self.assertTrue(run_dir)
            return {"gross_margin": {"2026E": 0.2}, "forecast_periods": ["2026E", "2027E", "2028E"]}

        with tempfile.TemporaryDirectory() as tmp, patch(
            "valuation.forecast.corporate.operating_cost.cost_agent.run_live_cost", live,
        ):
            result = run_item({
                "kind": "corporate", "role": "cost", "item_id": "cost", "name": "成本与费用", "run_dir": Path(tmp),
            })
        self.assertEqual(result["status"], "ok")
        self.assertIn("毛利率", result["brief"]["questions"][0])
        self.assertEqual(result["forecast"]["card"]["gross_margin"]["2026E"], 0.2)

    def test_peer_pool_drops_the_same_issuer(self):
        from valuation.methods.pb.peers import select_peer_candidates

        pool = [("600030.SH", "中信证券"), ("601688.SH", "华泰证券"), ("06030.HK", "中信证券H")]
        codes = [code for code, _name in select_peer_candidates("broker", "broker", "600030.SH", candidates=pool)]
        self.assertNotIn("600030.SH", codes)
        self.assertNotIn("06030.HK", codes)
        self.assertIn("601688.SH", codes)
        cross = [code for code, _name in select_peer_candidates("broker", "broker", "06030.HK", candidates=pool)]
        self.assertNotIn("600030.SH", cross)
        self.assertIn("601688.SH", cross)

    def test_peer_agent_supports_pb_metric_for_financial_valuation(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from valuation.methods.pe.peer_valuation.peer_agent import (
            ClassifyDeps, ClassifyDraft, CorePick, _classify_instructions, run_live_pb_peers,
        )

        deps = ClassifyDeps(company="汇丰控股", ticker="00005.HK", filled=[], y1="2026E", metric="pb")
        inst = _classify_instructions(SimpleNamespace(deps=deps))
        self.assertIn("目标 P/B", inst)
        self.assertIn("ROE", inst)

        fake_draft = ClassifyDraft(
            core=[CorePick(ticker="02388.HK", note="香港本地大型银行"), CorePick(ticker="02888.HK", note="国际银行")],
            model_pe=1.35,
            model_pe_reason="【估值依据】参考中银香港与渣打前瞻P/B，结合17% ROTE及高分红回购给予定价1.35x P/B。",
            rationale="跨国高ROE银行相对A股国有行存在合理溢价。",
        )
        inputs = {
            "security": {"company": "汇丰控股", "ticker": "00005.HK", "sector": "bank", "subsector": "bank", "market": "HK"},
            "peers": [
                {"ticker": "02388.HK", "name": "中银香港", "forward_pb": 1.15, "roe": 0.12},
                {"ticker": "02888.HK", "name": "渣打集团", "forward_pb": 1.25, "roe": 0.13},
            ],
        }
        forecast = {"years": [{"year": "2026E", "roe": 0.17, "bvps": 11.0}]}
        with patch("valuation.methods.pe.peer_valuation.peer_agent.classify_agent.run_sync",
                   return_value=SimpleNamespace(output=fake_draft)):
            out = run_live_pb_peers(inputs, forecast, model=object())
        self.assertIsNotNone(out)
        self.assertEqual(out["value"], 1.35)
        self.assertIn("【估值依据】", out["basis"])
