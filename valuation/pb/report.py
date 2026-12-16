"""P/B 估值底稿（research_dossier.md）与供批处理读取的快照（snapshot.json）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from valuation.pb.schema import SCHEMA_VERSION, SUBSECTOR_LABELS, extract_tagged, is_finite_number
from valuation.shared.io import dossier_path, dump_json


def _fmt_num(val: Any, suffix: str = "", digits: int = 2) -> str:
    if not is_finite_number(val):
        return "-"
    return f"{float(val):,.{digits}f}{suffix}"


def _fmt_pct(val: Any) -> str:
    if not is_finite_number(val):
        return "-"
    return f"{float(val):+.2%}"


def write_pb_snapshot(
    run_dir: Path,
    *,
    inputs: dict[str, Any],
    results: dict[str, Any],
) -> Path:
    sec = inputs["security"]
    summary = results["summary"]
    actual = results["actual"]
    status = results["valuation_status"]

    low = summary.get("target_price_low")
    high = summary.get("target_price_high")
    target_range = (
        f"{low:.2f} - {high:.2f}"
        if (is_finite_number(low) and is_finite_number(high))
        else None
    )

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "workflow": "pb",
        "method": "pb",
        "ticker": sec["ticker"],
        "canonical_code": sec["canonical_code"],
        "company": sec["company"],
        "sector": sec.get("sector"),
        "subsector": sec.get("subsector"),
        "sw_industry": sec.get("sw_industry"),
        "valuation_date": results["valuation_date"],
        "target_fiscal_year": results["target_fiscal_year"],
        "valuation_status": status,
        "price": results["price"],
        "currency": results["currency"],
        "actual_pb": actual.get("actual_pb"),
        "actual_bvps": actual.get("common_bvps"),
        "actual_period": actual.get("period"),
        "valuation": {
            "target_pb": summary.get("target_pb"),
            "target_bvps": summary.get("target_bvps"),
            "target_price": summary.get("target_price"),
            "target_range": target_range,
            "upside": summary.get("upside"),
            "rating": summary.get("rating"),
        },
        "missing_items": results.get("missing_items") or [],
    }
    path = run_dir / "snapshot.json"
    dump_json(path, snapshot)
    return path


def write_pb_dossier(
    run_dir: Path,
    *,
    inputs: dict[str, Any],
    research: dict[str, Any],
    forecast: dict[str, Any],
    results: dict[str, Any],
) -> Path:
    sec = inputs["security"]
    company = sec["company"]
    target_fy = results["target_fiscal_year"]
    actual = results["actual"]
    summary = results["summary"]
    sub_label = SUBSECTOR_LABELS.get(sec.get("subsector", ""), sec.get("subsector", ""))

    lines: list[str] = [
        f"# {company}（{sec['canonical_code']}）P/B 估值研究底稿",
        "",
        "## 1. 估值结论摘要",
        "",
        f"- **估值方法**：独立 A 股金融普通股 P/B 估值（{sec.get('sw_industry') or '-'} / {sub_label}）",
        f"- **估值基准日**：{results['valuation_date']}（行情价：{_fmt_num(results['price'], ' 元')}）",
        f"- **当期普通股 P/B**：{_fmt_num(actual.get('actual_pb'), '×')}（最新披露期 {actual.get('period') or '-'} 普通股 BVPS：{_fmt_num(actual.get('common_bvps'), ' 元/股')}；行情参考 P/B：{_fmt_num(actual.get('quote_reference_pb'), '×')}）",
        f"- **估值状态**：`{results['valuation_status']}`",
        f"- **{target_fy}E 预测普通股 BVPS**：{_fmt_num(summary.get('target_bvps'), ' 元/股')}",
        f"- **中性目标 P/B / 目标价**：{_fmt_num(summary.get('target_pb'), '×')} / {_fmt_num(summary.get('target_price'), ' 元')}（较现价空间：{_fmt_pct(summary.get('upside'))}，仅为价格差）",
        "",
    ]

    if results.get("missing_items"):
        lines.extend([
            "### 缺项与说明",
            "",
            *[f"- {item}" for item in results["missing_items"]],
            "",
        ])

    # 2. 历史普通股口径核对
    lines.extend([
        "## 2. 历史普通股口径核对",
        "",
        "| 报告期 | 归母权益（亿元） | 非普通股权益工具（亿元） | 归母普通股权益（亿元） | 期末普通股股数（百万股） | 披露BVPS（元） | 复算BVPS（元） | 归母普通股净利润（亿元） |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for rec in inputs.get("historical_annual") or []:
        lines.append(
            f"| {rec.get('period_label', '-')} | {_fmt_num(rec.get('parent_equity_yi'))} | "
            f"{_fmt_num(rec.get('other_equity_instruments_yi'))} | {_fmt_num(rec.get('common_equity_yi'))} | "
            f"{_fmt_num(rec.get('ending_shares_m'))} | {_fmt_num(rec.get('disclosed_bvps'))} | "
            f"{_fmt_num(rec.get('recomputed_bvps'))} | {_fmt_num(rec.get('common_net_profit_yi'))} |"
        )
    interim = inputs.get("latest_interim")
    if interim:
        lines.append(
            f"| {interim.get('period_label', '-')}（最新季末） | {_fmt_num(interim.get('parent_equity_yi'))} | "
            f"{_fmt_num(interim.get('other_equity_instruments_yi'))} | {_fmt_num(interim.get('common_equity_yi'))} | "
            f"{_fmt_num(interim.get('ending_shares_m'))} | {_fmt_num(interim.get('disclosed_bvps'))} | "
            f"{_fmt_num(interim.get('recomputed_bvps'))} | {_fmt_num(interim.get('common_net_profit_yi'))} |"
        )
    lines.append("")

    # 3. 事件研究时间线
    lines.extend([
        "## 3. 事件研究时间线与纳入/排除理由",
        "",
        f"- 检索窗口：{research.get('search_window_start', '-')} 至 {research.get('valuation_date', '-')}",
        f"- 检索状态：`{research.get('retrieval_status', '-')}`；剔除估值日后材料 {research.get('excluded_after_valuation_date_count', 0)} 条",
        "",
    ])
    events = research.get("events") or []
    if not events:
        lines.append("本次检索窗口内未检出需额外调整基准预测的重大公告事件。")
    else:
        lines.append("| 编号 | 日期 | 类别 | 状态 | 基准覆盖 | 标题与核对结论 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for e in events:
            lines.append(
                f"| {e.get('event_id')} | {e.get('event_date') or '-'} | {e.get('category')} | "
                f"{e.get('status')} | {e.get('in_baseline')} | {e.get('title')} — {e.get('formula_and_basis')} |"
            )
    lines.append("")

    # 4. 普通股权益滚动预测
    lines.extend([
        "## 4. 普通股盈利与权益滚动预测",
        "",
        "| 预测年度 | 起点权益（亿元） | 全年普通股利润（亿元） | 区间新增利润（亿元） | 区间股利（亿元） | OCI（亿元） | 其他变动（亿元） | 期末普通股权益（亿元） | 期末股数（百万股） | 预测BVPS（元） | 普通股ROE |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in results.get("yearly_results") or []:
        lines.append(
            f"| {row['period_label']} | {_fmt_num(row['begin_common_equity_yi'])} | "
            f"{_fmt_num(row['full_year_common_profit_yi'])} | {_fmt_num(row['remaining_common_profit_yi'])} | "
            f"{_fmt_num(row['common_dividends_yi'])} | {_fmt_num(row['common_oci_yi'])} | "
            f"{_fmt_num(row['other_equity_changes_yi'])} | {_fmt_num(row['ending_common_equity_yi'])} | "
            f"{_fmt_num(row['ending_common_shares_m'])} | {_fmt_num(row['bvps'])} | "
            f"{_fmt_pct(row['roe'])} |"
        )
    lines.append("")

    # 5. 同业可比与目标倍数
    peers = results["peers"]
    lines.extend([
        "## 5. 同业可比池与目标倍数",
        "",
        f"- 核心同业数：{peers['core_count']} 家（最低要求 {peers['min_core_required']} 家）",
        f"- 分位数：P25 = {_fmt_num(peers.get('p25'), '×')}，P50 = {_fmt_num(peers.get('p50'), '×')}，P75 = {_fmt_num(peers.get('p75'), '×')}",
        f"- 倍数依据：{peers.get('multiple_basis') or '-'}",
        "",
        f"| 同业公司 | 股价（元） | 实际BVPS | 当期P/B | {target_fy}E预测BVPS | {target_fy}E前瞻P/B | 核心池 | 说明 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | :---: | --- |",
    ])
    for p in peers.get("candidates") or []:
        lines.append(
            f"| {p['name']} ({p['ticker']}) | {_fmt_num(p.get('price'))} | {_fmt_num(p.get('actual_bvps'))} | "
            f"{_fmt_num(p.get('actual_pb'), '×')} | {_fmt_num(p.get('forward_bvps'))} | "
            f"{_fmt_num(p.get('forward_pb'), '×')} | {'是' if p.get('in_core_pool') else '否'} | "
            f"{p.get('exclusion_reason') or p.get('note') or '-'} |"
        )
    lines.append("")

    # 6. 估值倍数情景
    lines.extend([
        "## 6. 估值倍数情景",
        "",
        "| 情景 | 目标 P/B | 预测 BVPS（元） | 目标价（元） | 较现价空间（仅价格差） |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for key in ("bear", "neutral", "bull"):
        sc = results["scenarios"][key]
        lines.append(
            f"| {sc['label']} | {_fmt_num(sc.get('target_pb'), '×')} | {_fmt_num(sc.get('target_bvps'))} | "
            f"{_fmt_num(sc.get('target_price'))} | {_fmt_pct(sc.get('upside'))} |"
        )
    lines.append("")

    out_path = dossier_path(run_dir, company)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path
