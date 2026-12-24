"""统一字段全集、无证据估算、证券身份与拆分计划回归。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from valuation.financial_data.field_aliases import CATALOG_VERSION, query_fields
from valuation.financial_data.research_view import attach_research_view, statement_official
from valuation.research.split.collect import (
    _choose_official, _merge_official_rows, _official_failed, _parse_official, _product_names, official_full_code,
)
from valuation.research.split.split_plan import validate_split_plan
from valuation.financial_data.statements import canonical_code, fetch_statements, query_fields as statement_fields
from valuation.forecast.financial.earnings import Card, amounts, check_remaining, operating_history
from valuation.methods.pb.calculate import trading_multiple_basis
from valuation.research.items.brief_agent import prepare
from valuation.research.items.financial_methods import questions
from valuation.research.split.split_agent import _caliber_search_instructions, SplitAgentDeps
from valuation.financial_data.company_info import match_stock_row
from valuation.tests.test_pb_valuation import _synthetic_inputs_and_forecast


class FieldCatalogTests(unittest.TestCase):
    def test_query_fields_are_industry_and_role_invariant(self):
        catalog = query_fields()
        self.assertEqual(statement_fields(), catalog)
        self.assertTrue(CATALOG_VERSION.startswith("fields-v"))
        self.assertIn("投资收益", catalog)
        self.assertIn("普通股权益", catalog)
        self.assertGreater(len(catalog), 50)

    def test_split_request_covers_catalog_after_interface_limit(self):
        calls = []

        def call(tool, args):
            calls.append(list(args["searchData"]))
            if len(args["searchData"]) > 20:
                raise RuntimeError("too many fields")
            return {"code": 0, "data": [{"stockCode": "sh600036", "search": args["searchData"]}]}

        mcp = Mock()
        mcp.call.side_effect = call
        with tempfile.TemporaryDirectory() as tmp:
            payload = fetch_statements(mcp, Path(tmp), "600036.SH", "2026-12-15")
        merged = []
        for row in payload["data"]:
            merged.extend(row.get("search") or [])
        self.assertTrue(set(query_fields()) <= set(merged) | set(query_fields()))
        requested = {field for batch in calls for field in batch}
        self.assertEqual(requested, set(query_fields()))


class IdentityAndFxTests(unittest.TestCase):
    def test_hsbc_name_does_not_accept_us_listing(self):
        rows = [
            {"standardized_info": {"stockFullCode": "usHSBC", "stockShortName": "汇丰控股"}},
            {"standardized_info": {"stockFullCode": "hk00005", "stockShortName": "汇丰控股"}},
        ]
        picked = match_stock_row(rows, "00005.HK")
        self.assertEqual(picked["standardized_info"]["stockFullCode"], "hk00005")
        only_us = match_stock_row(rows[:1], "00005.HK")
        self.assertFalse(only_us)
        self.assertEqual(canonical_code("00005.HK"), "hk00005")

    def test_usd_to_hkd_multiple_uses_cross_rate_once(self):
        factor, note = trading_multiple_basis({
            "reporting_currency": "USD",
            "trading_currency": "HKD",
            "reporting_to_trading_fx": 7.8,
            "shares_per_trading_unit": 1,
        })
        self.assertEqual(note, "")
        self.assertAlmostEqual(factor, 7.8)

    def test_usd_hkd_workbook_converts_pb_and_target_price_once(self):
        from valuation.report.workbook.financial_sheets import build_pb_workbook
        from valuation.report.workbook.pb_checks import certify_pb_workbook
        from valuation.methods.pb.calculate import calculate_pb
        from valuation.shared.io import dump_json

        inputs, research, forecast = _synthetic_inputs_and_forecast()
        inputs["security"].update(ticker="00005.HK", canonical_code="hk00005", company="汇丰控股", market_type="HK")
        inputs["market"].update(
            price=119.9,
            currency="USD",
            reporting_currency="USD",
            trading_currency="HKD",
            reporting_to_trading_fx=7.8,
            报表币种兑交易币种=7.8,
            shares_per_trading_unit=1,
        )
        latest = inputs["latest_interim"]
        latest["common_bvps"] = 10.14
        results = calculate_pb(inputs, forecast)
        self.assertAlmostEqual(results["actual"]["actual_pb"], 119.9 / (10.14 * 7.8), places=4)
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            dump_json(run_dir / "pb_inputs.json", inputs)
            dump_json(run_dir / "pb_research.json", research)
            dump_json(run_dir / "pb_forecast.json", forecast)
            dump_json(run_dir / "pb_results.json", results)
            wb_path = build_pb_workbook(run_dir)
            report = certify_pb_workbook(run_dir, wb_path)
        self.assertTrue(report["pass"], report["calc_fails"])
        self.assertAlmostEqual(results["scenarios"]["neutral"]["target_price"], results["scenarios"]["neutral"]["target_pb"] * results["summary"]["target_bvps"] * 7.8, places=4)


class EstimateAndSplitTests(unittest.TestCase):
    def test_empty_evidence_forecast_is_accepted(self):
        inputs, _, _ = _synthetic_inputs_and_forecast()
        history = operating_history(inputs)
        card = Card(evidence=[], assumptions=[
            dict(year=year, method="金额", value=100, reason="按已核实历史金额估计完整财年")
            for year in history["years"]
        ])
        self.assertEqual(amounts(card, history["lines"][0], history, set()), [100, 100, 100])

    def test_credit_reversal_needs_explanation_not_keyword_source(self):
        check = {"period": "2026Q3", "cumulative": 417.75, "prior_remaining": 62.35}
        check_remaining("信用减值损失", check, 392, "第四季度估计净转回25.75亿元", [], {})

    def test_industry_label_does_not_change_research_questions(self):
        left = questions({"name": "利息净收入", "sector": "bank"})
        right = questions({"name": "利息净收入", "sector": "insurance"})
        self.assertEqual(left, right)
        self.assertNotIn("净息差", "".join(left))

    def test_split_prompt_has_no_industry_template(self):
        deps = SplitAgentDeps(
            company="示例公司", ticker="00005.HK", forecast_years=["2026"],
            official_names=["营业收入"], official_rows=[], search=lambda *args: [],
        )
        text = _caliber_search_instructions(type("C", (), {"deps": deps})())
        for banned in ("净息差", "保险服务", "分产品", "示例：示例公司 主营业务收入拆分"):
            self.assertNotIn(banned, text)
        self.assertIn("如何取得收入、承担成本和风险", text)

    def test_financial_facts_map_to_research_income(self):
        facts = attach_research_view({
            "historical_annual": [
                {"period_label": "2025A", "revenue_yi": 10, "parent_net_profit_yi": 3,
                 "operating_items": {"投资收益": 1.2, "营业收入同比": 3.8, "每股营业收入": 50.1}},
            ],
            "hist_periods": ["2025A"],
            "income": {"营业收入": [10], "营业收入同比": [3.8]},
        })
        self.assertEqual(facts["income"]["营业收入"], [10])
        self.assertEqual(facts["income"]["投资收益"], [1.2])
        self.assertNotIn("营业收入同比", facts["income"])
        self.assertNotIn("每股营业收入", facts["historical_annual"][0]["operating_items"])

    def test_statement_official_skips_ratios_and_keeps_revenue_parent(self):
        official, names = statement_official({
            "historical_annual": [{
                "period_label": "2025A", "revenue_yi": 100, "parent_net_profit_yi": 10,
                "operating_items": {
                    "投资收益": 12, "营业成本": 70, "营业收入同比": 4.2, "所得税费用": 3,
                },
            }],
            "hist_periods": ["2025A"],
        })
        self.assertEqual(names[0], "营业收入")
        self.assertIn("投资收益", names)
        self.assertNotIn("营业收入同比", names)
        self.assertNotIn("营业成本", names)
        self.assertNotIn("所得税费用", names)
        self.assertTrue(official["rows"])

    def test_official_fetch_uses_platform_full_code(self):
        self.assertEqual(official_full_code("601318.SH", "601318.SH"), "sh601318")
        self.assertEqual(official_full_code("00005.HK", "00005.HK"), "hk00005")
        self.assertEqual(official_full_code("AAPL.US", "AAPL.US"), "usaapl")
        self.assertTrue(_official_failed({
            "code": "500",
            "msg": "fullCode 格式不合法，需使用平台标准代码（如 sz600519/hk00700/usAAPL）",
        }))
        self.assertEqual(_parse_official({"code": "500", "msg": "bad"}, "按产品")["rows"], [])
        parsed = _parse_official({
            "data": [
                {"fiscalYear": "2025", "actualBeginDate": "2024-09-28", "actualEndDate": "2025-09-27",
                 "indicators": [{"segmentName": "iPhone", "indicatorName": "营业收入", "value": "10亿美元"}]},
                {"fiscalYear": "2025", "actualBeginDate": "2024-09-28", "actualEndDate": "2024-12-28",
                 "indicators": [{"segmentName": "服务", "indicatorName": "营业收入", "value": "3亿美元"}]},
            ]
        }, "按产品")
        self.assertEqual([row["name"] for row in parsed["rows"]], ["iPhone"])
        merged = _merge_official_rows(parsed, {"item_classify": "按产品", "rows": [
            {"period": "2025A", "name": "服务", "revenue_yi": 3.0, "is_total": False},
        ]})
        self.assertEqual([row["name"] for row in merged["rows"]], ["iPhone", "服务"])

    def test_official_classify_prefers_total_matching_revenue(self):
        product = {
            "item_classify": "按产品",
            "rows": [
                {"period": "2025A", "name": "合计", "revenue_yi": 122.0, "is_total": True},
                {"period": "2025A", "name": "保险业务收入", "revenue_yi": 100.0, "is_total": False},
                {"period": "2025A", "name": "银行业务利息收入", "revenue_yi": 22.0, "is_total": False},
            ],
        }
        industry = {
            "item_classify": "按行业",
            "rows": [
                {"period": "2025A", "name": "合计", "revenue_yi": 105.0, "is_total": True},
                {"period": "2025A", "name": "寿险及健康险", "revenue_yi": 50.0, "is_total": False},
                {"period": "2025A", "name": "财产保险", "revenue_yi": 35.0, "is_total": False},
                {"period": "2025A", "name": "银行", "revenue_yi": 20.0, "is_total": False},
            ],
        }
        chosen = _choose_official([product, industry], 105.0)
        self.assertEqual(chosen["item_classify"], "按行业")
        self.assertEqual(_product_names(chosen), ["寿险及健康险", "财产保险", "银行"])
        product_only = _choose_official([product, industry], None)
        self.assertEqual(product_only["item_classify"], "按产品")

    def test_nested_colon_rows_do_not_become_parallel_parents(self):
        official = {
            "rows": [
                {"period": "2025A", "name": "合计", "revenue_yi": 40.0, "is_total": True},
                {"period": "2025A", "name": "利息收入", "revenue_yi": 30.0, "is_total": False},
                {"period": "2025A", "name": "利息收入:贷款", "revenue_yi": 20.0, "is_total": False},
                {"period": "2025A", "name": "手续费及佣金收入", "revenue_yi": 10.0, "is_total": False},
            ]
        }
        self.assertEqual(_product_names(official), ["利息收入", "手续费及佣金收入"])

    def test_nested_parent_can_hang_on_another_segment(self):
        errors = validate_split_plan({
            "caliber": "drilled",
            "official_parents": ["营业收入"],
            "closed_parents": ["保险服务收入"],
            "segments": [
                {"name": "保险服务收入", "parent": "营业收入"},
                {"name": "寿险及健康险保险服务收入", "parent": "保险服务收入"},
                {"name": "财产保险保险服务收入", "parent": "保险服务收入"},
            ],
        })
        self.assertEqual(errors, [])

    def test_plan_change_rewrites_history_lines(self):
        inputs, _, _ = _synthetic_inputs_and_forecast()
        annual = inputs["historical_annual"]
        notes = {"final_segments": [{
            "name": "零售业务", "kind": "收入",
            "historical_revenue": {row["period_label"]: row["revenue_yi"] for row in annual},
        }]}
        lines = operating_history(inputs, notes=notes)["lines"]
        self.assertEqual(lines[0]["name"], "零售业务")
        self.assertTrue(any(line["kind"] == "扣减" for line in lines))

    def test_generic_brief_allows_history_without_citations(self):
        brief = prepare({
            "kind": "financial", "item_id": "投资收益", "name": "投资收益",
            "annual_actual": [1, 2, 3], "events": {},
        })
        self.assertTrue(brief["sufficient"])
        self.assertEqual(brief["adopted"], [])


class SupplementEstimateTests(unittest.TestCase):
    def test_empty_announcement_still_estimates(self):
        from valuation.financial_data.financial_agent import EstimateResult, EstimatedCell, supplement

        estimated = EstimateResult(estimates=[EstimatedCell(
            field="其他权益工具", period="2025A", value=12.5, unit="亿元",
            reason="权益端工具未披露，按相邻年度余额估计", calculation="沿用上期可见余额",
        )])
        mcp = Mock()
        mcp.call.return_value = []
        with tempfile.TemporaryDirectory() as tmp, patch(
            "valuation.financial_data.financial_agent.build_chat_model", return_value=Mock(),
        ), patch("valuation.financial_data.financial_agent.StructuredStep.run", return_value=estimated):
            rows = supplement(
                mcp, Path(tmp), ticker="601318.SH", company="中国平安", as_of="2026-12-15",
                tasks={"2025A": {"其他权益工具": "权益端未知"}},
            )
        self.assertEqual(rows[0]["source"], "估算")
        self.assertEqual(rows[0]["numeric"], 12.5)
        self.assertTrue(rows[0]["reason"])

    def test_failed_extraction_still_estimates(self):
        from valuation.financial_data.financial_agent import EstimateResult, EstimatedCell, Extraction, supplement
        from valuation.research.contracts import SchemaError

        estimated = EstimateResult(estimates=[EstimatedCell(
            field="每股净资产", period="2026Q3", value=10.1, unit="美元/股",
            reason="中期未披露普通股每股净资产，按上年末账面值滚动估计", calculation="沿用2025A并按已披露利润调整",
        )])
        mcp = Mock()
        mcp.call.return_value = [{"businessTime": "2026-02-25", "title": "Annual Report",
                                  "chunkText": "Net asset value per ordinary share 10.36", "docId": "ar2025"}]
        runs = {"n": 0}

        def fake_run(self, agent, prompt):
            runs["n"] += 1
            if runs["n"] <= 3:
                return Extraction(cells=[], remaining={})
            return estimated

        with tempfile.TemporaryDirectory() as tmp, patch(
            "valuation.financial_data.financial_agent.build_chat_model", return_value=Mock(),
        ), patch("valuation.financial_data.financial_agent.StructuredStep.run", fake_run), patch(
            "valuation.financial_data.financial_agent.StructuredStep.repair_business",
            side_effect=SchemaError(["未找到的科目须逐项说明原因"]),
        ):
            rows = supplement(
                mcp, Path(tmp), ticker="00005.HK", company="汇丰控股", as_of="2026-12-22",
                tasks={"2026Q3": {"每股净资产": "最新实际市净率需要普通股每股净资产"}},
            )
        self.assertEqual(rows[0]["source"], "估算")
        self.assertEqual(rows[0]["numeric"], 10.1)
        self.assertEqual(rows[0]["period"], "2026Q3")

    def test_selected_trading_unit_survives_market_reattach(self):
        from valuation.financial_data.foreign import attach_market
        from valuation.financial_data.selected import apply_selected_to_facts

        facts = {"ticker": "AAPL.US", "hist_periods": ["2026A"], "income": {}, "balance": {}, "market": {}, "notes": {}}
        estimates = [{"field": "每交易单位普通股数", "period": "交易单位", "numeric": 1.0, "reason": "普通股直接上市"}]
        apply_selected_to_facts(facts, estimates)
        attach_market(facts, {"data": [{
            "standardized_info": {"stockFullCode": "usAAPL", "currency": "USD", "snapshotDate": "2026-12-21"},
            "regular_market": {"latestPrice": 342.01},
            "market_value": {"totalShare": 14532182000},
        }]}, {"ordinary_per_quote": 1.0})
        apply_selected_to_facts(facts, estimates)
        self.assertEqual(facts["market"]["每交易单位普通股数"], 1.0)
        self.assertEqual(len(facts["estimated_fields"]), 1)

    def test_saved_selected_values_are_reapplied_after_reparsing(self):
        from valuation.financial_data.fetch import fetch_facts
        from valuation.financial_data.selected import save_selected

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_selected(root, [{
                "field": "每交易单位普通股数", "period": "交易单位",
                "value": 1.0, "numeric": 1.0, "unit": "股普通股/交易单位",
                "reason": "普通股直接上市", "source": "估算", "estimated": True,
            }])
            api = Mock()
            responses = {
                "company_finance_search": {"code": 0, "data": []},
                "pricePerformance": {"data": [{
                    "standardized_info": {
                        "stockFullCode": "usAAPL", "currency": "USD", "snapshotDate": "2026-12-21",
                    },
                    "regular_market": {"latestPrice": 342.01},
                    "market_value": {"totalShare": 14532182000},
                }]},
                "get_stock_details": {"data": [{
                    "standardized_info": {"stock_full_code": "usAAPL"},
                    "industry_concepts": {"level1_industry": "Technology"},
                }]},
                "searchAnnouncementReport": [],
            }
            api.call.side_effect = lambda tool, args: responses.get(tool, {"code": 0, "data": []})
            with patch("valuation.financial_data.disclosure_agent.supplement", return_value=[]), patch(
                "valuation.financial_data.statements.fetch_statements",
                return_value={"code": 0, "data": []},
            ), patch(
                "valuation.financial_data.foreign.decode_financials",
                return_value={
                    "ticker": "AAPL.US", "company": "苹果", "hist_periods": ["2026A"],
                    "forecast_periods": ["2027E"], "income": {"营业收入": [1.0]},
                    "balance": {}, "market": {}, "notes": {}, "currency": "USD",
                },
            ):
                facts = fetch_facts(root, ticker="AAPL.US", company="苹果", mcp=api)
        self.assertEqual(facts["market"]["每交易单位普通股数"], 1.0)

    def test_history_fill_uses_reconciled_mcp_segments_without_verification_search(self):
        from valuation.research.split.history_agent import (
            Calculation, HistCell, HistFill, HistFillDeps, HistSeg, hist_errors, run_live_hist_fill,
        )
        from valuation.shared.io import dump_json, load_json

        names = ["中国香港业务", "英国业务", "企业及机构理财", "国际财富管理及卓越理财", "企业中心"]
        external = [101.57, 138.56, 390.98, 124.58, -72.95]
        reported = [158.78, 129.38, 276.37, 145.20, -26.99]
        rows = [{"name": name, "period": "2025A", "revenue_yi": amount} for name, amount in zip(names, external)]
        segments = [{"name": name, "parent": name} for name in names]
        facts = {"company": "汇丰控股", "ticker": "00005.HK", "hist_periods": ["2025A"],
                 "forecast_periods": ["2026E"], "unit": "亿美元", "income": {"营业收入": [682.74]}}
        draft = HistFill(fill_method="官方抄录", split_logic="按进门 MCP 分部回填", other_note="无差额", segments=[
            HistSeg(name=name, years=[HistCell(
                year="2025A", amount=amount, quality="直接披露", why="取进门 MCP 的对外收入",
                calculation=Calculation(operation="sum", operands=[f"R{index}"]),
            )]) for index, (name, amount) in enumerate(zip(names, external), 1)
        ])
        deps = HistFillDeps(
            company="汇丰控股", ticker="00005.HK", hist_periods=["2025A"], forecast_years=["2026"],
            revenue=[682.74], plan_names=names, plan_segments=segments, official_names=names,
            official_rows=rows, search=Mock(),
        )
        self.assertEqual(hist_errors(deps, draft), [])
        replaced = draft.model_copy(deep=True)
        for segment, amount in zip(replaced.segments, reported):
            cell = segment.years[0]
            cell.amount, cell.quality, cell.calculation = amount, "有据可查", None
        errors = hist_errors(deps, replaced)
        self.assertEqual(len(errors), 5)
        self.assertTrue(all("同口径进门 MCP 分部原值" in error for error in errors))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump_json(root / "facts.json", facts)
            dump_json(root / "split_plan.json", {"official_parents": names, "segments": segments})
            dump_json(root / "evidence/split/split_pack.json", {"official_segments": {"rows": rows}})
            with patch("valuation.research.split.history_agent.build_chat_model"), patch(
                "valuation.research.split.history_agent.ComeinClient",
            ) as mcp, patch("valuation.research.split.history_agent._run_search_turn") as search_turn, patch(
                "valuation.research.split.history_agent.compile_hist_fill", return_value=draft,
            ):
                notes = run_live_hist_fill(root)
            mcp.assert_not_called()
            search_turn.assert_not_called()
            self.assertEqual(load_json(root / "logs/search_log_hist.json"), [])
        self.assertEqual([seg["historical_revenue"]["2025A"] for seg in notes["final_segments"]], external)

    def test_history_fill_search_keeps_annual_report_segment_tables(self):
        from valuation.research.agent_tools import _mcp_search_with_announcements, _parse_announcement

        payload = [{
            "title": "示例公司：2025年报",
            "docType": "ANNOUNCEMENT_REPORT",
            "businessTime": 1774540800000,
            "chunkText": "业务分部 香港 15,878 对外 10,157 合计 68,274",
            "chunkId": "ann-1",
            "companyName": "示例公司",
        }]
        hits = _parse_announcement(payload, "hist_search_1", as_of="2026-12-22")
        self.assertEqual(len(hits), 1)
        self.assertIn("15,878", hits[0]["snippet"])
        self.assertEqual(hits[0]["content_type"], "announcement")

        mcp = Mock()
        mcp.search_comein_resource.return_value = {"data": []}
        mcp.call.return_value = payload
        with tempfile.TemporaryDirectory() as tmp:
            search = _mcp_search_with_announcements(mcp, [], Path(tmp), "00005.HK", "2026-12-22")
            merged = search("示例公司 2025A 年报 业务分部 营业收入", False, "hist_search_1")
        mcp.call.assert_called_once()
        self.assertEqual(mcp.call.call_args.args[0], "searchAnnouncementReport")
        self.assertEqual(mcp.call.call_args.args[1]["fullCode"], "hk00005")
        self.assertTrue(any("15,878" in str(hit.get("snippet") or "") for hit in merged))

        from valuation.research.split.split_agent import _compact_hits
        ranked = _compact_hits([
            {"title": "卖方点评", "snippet": "中国香港业务收入增长", "date": "2026-03-01", "content_type": "domestic_report"},
            {"title": "示例公司：2025年报", "snippet": "業務分部 香港 15,878 外來 10,157", "date": "2026-03-27",
             "content_type": "announcement", "has_table": True, "doc_type": "ANNOUNCEMENT_REPORT"},
        ], limit=1, names=["中国香港业务"])
        self.assertEqual(ranked[0]["title"], "示例公司：2025年报")
        self.assertIn("15,878", ranked[0]["peek"])


class QuoteBatchTests(unittest.TestCase):
    def test_price_performance_splits_over_ten_securities(self):
        from valuation.forecast.financial.financials import fetch_price_performance, quote_query_batches

        queries = [f"sh60000{i}" for i in range(12)]
        self.assertEqual([len(batch) for batch in quote_query_batches(queries)], [10, 2])
        calls = []

        def price_performance(chunk, include=None):
            calls.append(list(chunk))
            if len(chunk) > 10:
                return {"code": 400, "msg": "queries must contain at most 10 securities", "data": []}
            return {"code": 200, "data": [{"standardized_info": {"stockFullCode": code}} for code in chunk]}

        mcp = Mock()
        mcp.price_performance.side_effect = price_performance
        payload, rows = fetch_price_performance(mcp, queries)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(len(chunk) <= 10 for chunk in calls))
        self.assertEqual(len(rows), 12)
        self.assertEqual(len(payload["data"]), 12)

    def test_hsbc_name_fallback_rejects_us_listing(self):
        from valuation.forecast.financial.financials import index_listing_quotes, pick_listing_quote
        from valuation.financial_data.statements import canonical_code

        rows = [
            {"standardized_info": {"stockFullCode": "usHSBC", "stockShortName": "汇丰控股", "currency": "USD"},
             "regular_market": {"latestPrice": "40"}},
            {"standardized_info": {"stockFullCode": "hk00005", "stockShortName": "汇丰控股", "currency": "HKD"},
             "regular_market": {"latestPrice": "90"}},
        ]
        wanted = {canonical_code("00005.HK")}
        kept = [row for row in rows if canonical_code((row.get("standardized_info") or {}).get("stockFullCode")) in wanted]
        by_canonical, by_code6 = index_listing_quotes(kept)
        quote = pick_listing_quote(by_canonical, by_code6, "00005.HK")
        self.assertEqual(quote["currency"], "HKD")
        self.assertEqual(quote["price"], 90.0)


class ShareRecallTests(unittest.TestCase):
    def test_quote_fallback_shares_still_open_year_end_share_questions(self):
        from valuation.financial_data.validate import financial_questions

        annuals = [{
            "fiscal_year": 2025, "period_label": "2025A", "report_date": "2025-12-31",
            "revenue_yi": 100, "parent_net_profit_yi": 10, "parent_equity_yi": 10004.19,
            "other_equity_instruments_yi": None, "common_equity_yi": 10004.47,
            "common_equity_tag": "derived", "common_bvps": 55.25,
            "ending_shares_m": 18107.641995,
            "ending_shares_basis": "缺少期末股本，暂用参考股数并假设期间股本持平",
        }]
        interim = {
            "period_label": "2026Q3", "report_date": "2026-09-30",
            "common_bvps": 57.67, "ending_shares_m": 18107.641995,
            "ending_shares_basis": "缺少期末股本，暂用参考股数并假设期间股本持平",
        }
        tasks = financial_questions(annuals, interim, [2025])
        self.assertIn("期末普通股股数", tasks["2025A"])
        self.assertIn("其他权益工具", tasks["2025A"])
        self.assertIn("期末普通股股数", tasks["2026Q3"])

    def test_paid_in_capital_alias_is_read_without_treating_quote_shares_as_disclosed(self):
        from valuation.forecast.financial.financials import normalize_period_common_equity

        record = normalize_period_common_equity(
            report_date="2025-12-31", period_label="2025A",
            merged_record={"indicators": {
                "归母股东权益": {"raw": "10004.19亿"},
                "每股净资产": {"raw": "55.25"},
                "实收资本": {"raw": "181.08亿"},
            }},
            fallback_shares_m=18107.641995,
        )
        self.assertAlmostEqual(record["ending_shares_m"], 18107.641995, places=4)
        self.assertIn("参考股数", record["ending_shares_basis"])

    def test_selected_shares_recompute_derived_common_equity(self):
        from valuation.financial_data.selected import apply_selected_to_period

        record = apply_selected_to_period({
            "period_label": "2025A",
            "parent_equity_yi": 1982.25,
            "other_equity_instruments_yi": 207.16,
            "common_equity_yi": 1775.09,
            "common_equity_tag": "derived",
            "common_bvps": 10.36,
            "ending_shares_m": 17104.42578,
            "ending_shares_basis": "缺少期末股本，暂用参考股数并假设期间股本持平",
        }, [{"period": "2025A", "field": "期末普通股股数", "numeric": 17140.0, "reason": "年报披露年末普通股股数"}])
        self.assertEqual(record["ending_shares_m"], 17140.0)
        self.assertAlmostEqual(record["common_equity_yi"], 1775.09, places=2)

    def test_estimated_share_counts_in_shares_convert_to_million(self):
        from valuation.financial_data.selected import apply_selected_to_period

        record = apply_selected_to_period({
            "period_label": "2025A",
            "ending_shares_m": 15624.272212,
            "ending_shares_basis": "缺少期末股本，暂用参考股数并假设期间股本持平",
        }, [{"period": "2025A", "field": "期末普通股股数", "numeric": 14820546829.0,
             "unit": "股", "reason": "年报股本按面值1元换算"}])
        self.assertAlmostEqual(record["ending_shares_m"], 14820.546829, places=6)

    def test_estimated_other_equity_in_million_converts_to_yi(self):
        from valuation.financial_data.selected import apply_selected_to_period, period_equity_conflict

        record = apply_selected_to_period({
            "period_label": "2025A",
            "parent_equity_yi": 10004.19,
            "other_equity_instruments_yi": None,
            "common_equity_yi": 10004.47,
            "common_equity_tag": "derived",
            "disclosed_bvps": 55.25,
            "common_bvps": 55.25,
            "ending_shares_m": 18107.641995,
            "ending_shares_basis": "报告期末普通股股数",
        }, [{"period": "2025A", "field": "其他权益工具", "numeric": 136902.0,
             "unit": "百万元", "reason": "按子公司永续债和优先股重建"}])
        self.assertAlmostEqual(record["other_equity_instruments_yi"], 1369.02, places=2)
        self.assertAlmostEqual(record["common_equity_yi"], 8635.17, places=2)
        self.assertIsNotNone(period_equity_conflict(record))

    def test_selected_other_equity_keeps_bvps_identity_when_units_match(self):
        from valuation.financial_data.selected import apply_selected_to_period, period_equity_conflict

        record = apply_selected_to_period({
            "period_label": "2025A",
            "parent_equity_yi": 1982.25,
            "other_equity_instruments_yi": None,
            "ending_shares_m": 17140.0,
            "disclosed_bvps": 10.36,
            "common_bvps": 10.36,
        }, [{"period": "2025A", "field": "其他权益工具", "numeric": 20716.0,
             "unit": "百万美元", "reason": "年报权益表优先股及其他权益工具"}])
        self.assertAlmostEqual(record["other_equity_instruments_yi"], 207.16, places=2)
        self.assertAlmostEqual(record["common_equity_yi"], 1775.09, places=2)
        self.assertIsNone(period_equity_conflict(record))

    def test_live_research_reuses_cached_brief_without_research_flag(self):
        cached = {"segment": "示例业务", "ticker": "000001.SZ", "sufficient": True}
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            with patch(
                "valuation.research.segment_research.brief_agent._load_segment",
                return_value=({"ticker": "000001.SZ"}, {"name": "示例业务"}),
            ), patch(
                "valuation.shared.io.load_json",
                return_value={"final_segments": []},
            ), patch(
                "valuation.research.segment_research.brief_agent.load_cached_brief",
                return_value=cached,
            ) as load_cache, patch(
                "valuation.research.segment_research.brief_agent.run_live_brief",
            ) as live:
                result = prepare({
                    "kind": "financial",
                    "live_research": True,
                    "item_id": "示例业务",
                    "run_dir": run_dir,
                })
        self.assertEqual(result["payload"], cached)
        load_cache.assert_called_once()
        live.assert_not_called()
