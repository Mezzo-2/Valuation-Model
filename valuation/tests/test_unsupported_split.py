from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from valuation.research.segment_split.schema import unsupported_zero_history, validate_split
from valuation.research.contracts import SchemaError
from valuation.research.segment_split.hist_agent import (
    Calculation, HistCell, HistFill, HistFillDeps, HistSeg, SourceDocument, compile_hist_fill, hist_errors, notes_from_draft,
)
from valuation.research.segment_split.split_plan import (
    annual_parent_rows, missing_parent_years, official_row_amount,
    plug_parent_residuals, resolve_unsupported_children,
)


class UnsupportedSplitTests(unittest.TestCase):
    years = ["2023A", "2024A", "2025A"]

    def child(self, name="待拆业务", amount=0, quality="兜底"):
        return {"name": name, "parent": "父项",
                "historical_revenue": dict.fromkeys(self.years, amount),
                "data_quality": dict.fromkeys(self.years, quality)}

    def official(self):
        return [{"name": "父项", "period": year, "revenue_yi": amount}
                for year, amount in zip(self.years, [80, 90, 100])]

    def test_all_unsupported_children_collapse_to_disclosed_parent(self):
        rows = [self.child(), self.child("父项其他", 100, "倒推")]
        original = deepcopy(rows)
        fixed, decisions = resolve_unsupported_children(rows, self.years, self.official(), ["父项"], last_total=200)
        self.assertEqual(rows, original)
        self.assertEqual([r["name"] for r in fixed], ["父项"])
        self.assertEqual(list(fixed[0]["historical_revenue"].values()), [80, 90, 100])
        self.assertEqual(fixed[0]["revenue_share_latest"], .5)
        self.assertTrue(decisions[0]["collapsed"])
        self.assertFalse(unsupported_zero_history(fixed[0], self.years))

    def test_supported_child_survives_and_residual_is_replaced_once(self):
        rows = [self.child(), self.child("已披露业务", 50, "直接披露"), self.child("父项其他", 50, "倒推")]
        fixed, decisions = resolve_unsupported_children(rows, self.years, self.official(), ["父项"])
        self.assertFalse(decisions[0]["collapsed"])
        fixed, _ = plug_parent_residuals(fixed, self.years, self.official(), ["父项"])
        self.assertEqual([r["name"] for r in fixed], ["已披露业务", "父项其他"])
        self.assertEqual(list(fixed[1]["historical_revenue"].values()), [30, 40, 50])
        again, _ = plug_parent_residuals(fixed, self.years, self.official(), ["父项"])
        self.assertEqual(again, fixed)

    def test_real_zero_and_nonzero_history_are_retained(self):
        for amount, quality in [(0, "直接披露"), (0, "有据可查"), (20, "兜底")]:
            with self.subTest(amount=amount, quality=quality):
                rows = [self.child(amount=amount, quality=quality)]
                fixed, decisions = resolve_unsupported_children(rows, self.years, self.official(), ["父项"])
                self.assertEqual(fixed, rows)
                self.assertEqual(decisions, [])

    def test_missing_parent_data_is_not_filled_with_zero(self):
        self.assertEqual(missing_parent_years(self.official()[1:], self.years, ["父项"]), {"父项": ["2023A"]})
        with self.assertRaisesRegex(SchemaError, "缺少年报父项历史收入"):
            resolve_unsupported_children([self.child()], self.years, self.official()[1:], ["父项"])

    def test_dropping_a_zero_child_does_not_require_falling_back_to_parent(self):
        supported = self.child("有独立收入的子项", 50, "有据可查")
        official = self.official()[1:]
        resolved, decisions = resolve_unsupported_children([self.child(), supported], self.years, official, ["父项"])
        self.assertEqual(resolved, [supported])
        self.assertFalse(decisions[0]["collapsed"])
        resolved, _ = plug_parent_residuals(resolved, self.years, official, ["父项"])
        self.assertEqual(resolved[0], supported)
        self.assertEqual(resolved[1]["historical_revenue"], {"2023A": 0, "2024A": 40, "2025A": 50})
        self.assertEqual(resolved[1]["data_quality"], {"2023A": "兜底", "2024A": "倒推", "2025A": "倒推"})

    def test_reestimate_keeps_split_when_prior_year_parent_is_unavailable(self):
        segments = [{"name": "业务甲", "parent": "父项"}, {"name": "业务乙", "parent": "父项"},
                    {"name": "其他", "parent": ""}]
        rows = [*self.official()[1:], {"name": "旧口径合计", "period": "2023A", "revenue_yi": 80}]
        report = {"title": "旧口径业务构成", "date": "2025-03-01", "snippet": "2023年旧口径合计80，业务甲占75%"}
        deps = HistFillDeps(
            company="测试公司", ticker="123456", hist_periods=self.years, forecast_years=[],
            revenue=[80, 90, 100], plan_names=[s["name"] for s in segments], plan_segments=segments,
            official_names=["父项"], official_rows=rows, prior_hits=[report],
            parent_history_gaps={"父项": ["2023A"]}, search=lambda *_: [], verbose=False,
        )
        draft = HistFill(fill_method="结构推算", split_logic="测试", other_note="测试", segments=[
            HistSeg(name=name, years=[HistCell(year=y, amount=0, quality=quality, why="测试依据") for y in self.years])
            for name, quality in [("业务甲", "推算"), ("业务乙", "推算"), ("其他", "倒推")]
        ])
        fixed = draft.model_copy(deep=True)
        fixed.source_documents = [SourceDocument(title=report["title"], date=report["date"])]
        for row, values, share in zip(fixed.segments, [(60, 67.5, 75), (20, 22.5, 25)], [75, 25]):
            row.years = [HistCell(year=y, amount=value, quality="推算", why=f"按历史占比{share}%分配当年旧口径或父项合计",
                                 calculation=Calculation(operation="product", operands=[ref, share / 100]))
                         for y, value, ref in zip(self.years, values, ["R3", "R1", "R2"])]
        fixed.segments[-1].years = [
            HistCell(year=y, amount=0, quality="倒推", why="公司营收减两项",
                     calculation=Calculation(operation="difference", operands=["TOTAL", "SEG:业务甲", "SEG:业务乙"]))
            for y in self.years
        ]
        with patch("valuation.research.segment_split.hist_agent.fill_agent.run_sync",
                   side_effect=[SimpleNamespace(output=value, all_messages=lambda: []) for value in (draft, fixed)]) as generate:
            result = compile_hist_fill(deps, model=object())
        self.assertEqual(generate.call_count, 2)
        self.assertIn(report["snippet"], generate.call_args_list[0].args[0])
        self.assertIn("分部加总 0.0 对不上 营业收入 80", generate.call_args_list[1].args[0])
        facts = {"hist_periods": self.years, "income": {"营业收入": deps.revenue}}
        plan = {"caliber": "drilled", "segments": segments, "official_parents": ["父项"]}
        notes = notes_from_draft(facts, plan, {"rows": rows}, result, hits=[report])
        self.assertEqual([row["name"] for row in notes["final_segments"]], deps.plan_names)
        first = notes["final_segments"][0]
        self.assertEqual(first["historical_revenue"]["2023A"], 60)
        self.assertEqual(first["data_quality"]["2023A"], "推算")
        self.assertIn("75%", first["historical_basis"]["2023A"])

    def test_supported_parent_residual_survives_year_without_disclosure(self):
        child = self.child("已拆业务", 70, "推算")
        residual = self.child("父项其他", 20, "推算")
        residual["historical_basis"] = dict.fromkeys(self.years, "按可比年未单列业务占比估算")
        fixed, _ = plug_parent_residuals([child, residual], self.years, self.official()[1:], ["父项"])
        row = fixed[1]
        self.assertEqual(row["historical_revenue"], {"2023A": 20, "2024A": 20, "2025A": 30})
        self.assertEqual(row["data_quality"], {"2023A": "推算", "2024A": "倒推", "2025A": "倒推"})
        self.assertIn("可比年", row["historical_basis"]["2023A"])

    def test_comparative_anchors_and_closed_children(self):
        rows = self.official()
        mapping = {"parent": "父项", "year": "2024A", "source_rows": [],
                   "comparative_amount": 95, "evidence": "最新年报可比附注"}
        effective = annual_parent_rows(rows, self.years, ["父项"], [mapping])
        self.assertEqual(official_row_amount(rows, "2024A", "父项"), 90)
        self.assertEqual(official_row_amount(effective, "2024A", "父项"), 95)
        known = self.child("披露明细", 60, "直接披露")
        estimated = self.child("待分配明细", 20, "推算")
        fixed, added = plug_parent_residuals([known, estimated], self.years, effective, ["父项"],
                                           closed_parents={"父项"})
        self.assertEqual(added, [])
        self.assertEqual(fixed[0]["historical_revenue"], dict.fromkeys(self.years, 60))
        self.assertEqual(fixed[1]["historical_revenue"], dict(zip(self.years, [20, 35, 40])))
        self.assertEqual(estimated["historical_revenue"], dict.fromkeys(self.years, 20))

    def test_reviewed_comparative_zero_and_prior_name_restore_parent(self):
        rows = [
            {"name": "原父项", "period": "2024A", "revenue_yi": 90},
            {"name": "父项", "period": "2025A", "revenue_yi": 100},
        ]
        zero = {"parent": "父项", "year": "2023A", "source_rows": [], "disclosed_zero": True,
                "evidence": "年报比较表该分部无收入，原有分部覆盖合并收入"}
        alias = {"parent": "父项", "year": "2024A", "source_rows": ["原父项"],
                 "evidence": "年报比较表以当前名称列示上年金额"}
        resolved = annual_parent_rows(rows, self.years, ["父项"], [zero, alias])
        fixed, _ = resolve_unsupported_children([self.child()], self.years, resolved, ["父项"])
        self.assertEqual(fixed[0]["historical_revenue"], {"2023A": 0, "2024A": 90, "2025A": 100})
        with self.assertRaisesRegex(SchemaError, "口径依据"):
            annual_parent_rows(rows, self.years, ["父项"], [{**zero, "evidence": ""}, alias])

    def test_annual_name_change_and_documented_aggregation(self):
        official = [
            {"name": "制冷部件业务", "period": "2023A", "revenue_yi": 80},
            {"name": "旧甲", "period": "2024A", "revenue_yi": 50},
            {"name": "旧乙", "period": "2024A", "revenue_yi": 40},
            {"name": "制冷部件", "period": "2025A", "revenue_yi": 100},
        ]
        mapping = {"parent": "制冷部件", "year": "2024A", "source_rows": ["旧甲", "旧乙"],
                   "evidence": "测试年报重述的分类说明"}
        parents = ["制冷部件"]
        resolved = annual_parent_rows(official, self.years, parents, [mapping])
        child = {**self.child(), "parent": "制冷部件"}
        fixed, _ = resolve_unsupported_children([child], self.years, resolved, parents)
        self.assertEqual(fixed[0]["historical_revenue"], dict(zip(self.years, [80, 90, 100])))
        with self.assertRaisesRegex(SchemaError, "已计入"):
            annual_parent_rows(official, self.years, [*parents, "旧甲"], [mapping])

    def test_direct_parent_removes_legacy_zero_residual(self):
        parent = self.child("父项", quality="直接披露")
        parent["historical_revenue"] = dict(zip(self.years, [80, 90, 100]))
        rows = [parent, self.child("父项其他")]
        resolved, _ = resolve_unsupported_children(rows, self.years, self.official(), ["父项"])
        fixed, _ = plug_parent_residuals(resolved, self.years, self.official(), ["父项"])
        self.assertEqual(fixed, [parent])

    def test_exact_unit_conversion_and_parent_proxy_fallback(self):
        period = ["2025A"]
        rows = [{"name": "父项", "period": "2025A", "revenue_raw": "339.3987万元",
                 "revenue_yi": 0.033939870000000004}]
        self.assertEqual(str(official_row_amount(rows, period[0], "父项")), "0.03393987")
        child = self.child("未单列业务", amount=0.03393987, quality="推算")
        fixed, _ = resolve_unsupported_children([child], period, rows, ["父项"])
        self.assertEqual(fixed[0]["name"], "父项")
        self.assertEqual(fixed[0]["historical_revenue"], {"2025A": 0.03393987})

    def test_unmapped_zero_cannot_be_silently_deleted(self):
        row = self.child()
        row["parent"] = ""
        with self.assertRaisesRegex(SchemaError, "无法退回"):
            resolve_unsupported_children([row], self.years, self.official(), ["父项"])

    def test_605376_old_disclosures_and_other_reconcile_without_annual_mapping(self):
        official = {"rows": [
            {"name": name, "period": "2023A", "revenue_yi": amount}
            for name, amount in [
                ("镍粉", 5.0025), ("铜粉", 0.23075453), ("银包铜粉", 0.54933416),
                ("银粉", 0.24338037), ("合金粉", 0.03918627), ("硅粉", 0.00359121),
            ]
        ]}
        parents = ["镍基产品", "铜基产品", "银粉", "合金"]
        proposal = [{"name": "镍粉", "parent": "镍基产品"}, {"name": "合金粉", "parent": "合金"}]
        facts = {"hist_periods": ["2023A"], "income": {"营业收入": [6.8891]}}
        plan = {"official_parents": parents, "segments": proposal}
        deps = HistFillDeps(
            company="博迁新材", ticker="605376", hist_periods=["2023A"], forecast_years=[],
            revenue=[6.8891], plan_names=["镍粉", "合金粉"], plan_segments=proposal,
            official_names=parents, official_rows=official["rows"], search=lambda *_: [],
        )
        draft = HistFill(fill_method="结构推算", split_logic="按可比口径归并", other_note="公司差额",
                         segments=[
            HistSeg(name=name, parent=name if name in parents else "", years=[
                HistCell(year="2023A", amount=amount, quality=quality, why="按披露与可比口径计算",
                         calculation=Calculation(operation=operation, operands=operands))
            ])
            for name, amount, quality, operation, operands in [
                ("镍基产品", 5.0025, "直接披露", "sum", ["R1"]),
                ("铜基产品", 0.78008869, "推算", "sum", ["R2", "R3"]),
                ("银粉", 0.24338037, "直接披露", "sum", ["R4"]),
                ("合金", 0.04277748, "推算", "sum", ["R5", "R6"]),
                ("其他", 0.82394467, "倒推", "difference", ["TOTAL", *[f"SEG:{name}" for name in parents]]),
            ]
        ])
        original = draft.model_dump()
        self.assertTrue(any("分部加总 6.89269121" in error and "差额 0.00359121" in error
                            for error in hist_errors(deps, draft)))
        self.assertEqual(draft.model_dump(), original)
        draft.segments[-1].years[0].amount = 0.82035346
        self.assertEqual(hist_errors(deps, draft), [])
        notes = notes_from_draft(facts, plan, official, draft)
        self.assertEqual(
            [(row["name"], row["historical_revenue"]["2023A"]) for row in notes["final_segments"]],
            [(row.name, row.years[0].amount) for row in draft.segments],
        )

    def test_hist_fill_serializes_agent_replacement_without_changing_candidate_plan(self):
        facts = {"company": "测试公司", "ticker": "123456", "hist_periods": self.years,
                 "unit": "亿元", "income": {"营业收入": [90, 100, 110]}}
        plan = {"caliber": "drilled", "official_parents": ["父项"],
                "segments": [{"name": "待拆业务", "parent": "父项"}]}
        draft = HistFill(fill_method="结构推算", split_logic="由 Agent 收回父项",
                         other_note="公司营业收入减父项", segments=[
            HistSeg(name="父项", parent="父项", years=[
                HistCell(year=y, amount=amount, quality="直接披露", why="年报原行",
                         calculation=Calculation(operation="sum", operands=[f"R{i}"]))
                for i, (y, amount) in enumerate(zip(self.years, [80, 90, 100]), 1)
            ]),
            HistSeg(name="其他", years=[
                HistCell(year=y, amount=10, quality="倒推", why="公司营收减父项",
                         calculation=Calculation(operation="difference", operands=["TOTAL", "SEG:父项"]))
                for y in self.years
            ]),
        ])
        notes = notes_from_draft(facts, plan, {"rows": self.official()}, draft)
        self.assertEqual([s["name"] for s in notes["final_segments"]], ["父项", "其他"])
        self.assertEqual(plan["segments"], [{"name": "待拆业务", "parent": "父项"}])
        self.assertEqual(validate_split(notes, facts), [])
        self.assertIn("由 Agent 收回父项", notes["split_explanation"]["拆分逻辑"])
        notes["final_segments"][0] = self.child()
        self.assertTrue(any("不能进入预测" in e for e in validate_split(notes, facts)))


if __name__ == "__main__":
    unittest.main()
