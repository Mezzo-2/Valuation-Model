"""拆分步出口：照搬券商拆法，挂回年报父口径。不含数字。"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from valuation.financial_data.fetch import parse_amount_decimal
from valuation.research.split.schema import unsupported_zero_history
from valuation.research.contracts import SchemaError
from valuation.shared.io import load_json

PLAN_CALIBERS = frozenset({"official", "drilled"})
RESIDUAL_NAMES = frozenset({"其他", "其他业务", "其他主营业务", "其他主营"})
_BARE_RESIDUALS = RESIDUAL_NAMES | frozenset({"其余", "其余部分", "其他部分"})
_RESIDUAL_TAILS = ("其他部分", "其余部分", "其他业务", "其余", "其他")


def parent_residual_name(parent: str) -> str:
    return f"{str(parent or '').strip()}其他"


def _matches_parent_residual(name: str, parent: str) -> bool:
    text = str(name or "").strip()
    host = str(parent or "").strip()
    if not text or not host or not text.startswith(host):
        return False
    return text[len(host):].strip() in _RESIDUAL_TAILS


def is_residual_name(
    name: str,
    *,
    parent: str = "",
    official_parents: list[str] | tuple[str, ...] | None = None,
) -> bool:
    text = str(name or "").strip()
    if not text:
        return False
    if text in _BARE_RESIDUALS:
        return True
    host = str(parent or "").strip()
    if host and _matches_parent_residual(text, host):
        return True
    for official in official_parents or ():
        official = str(official or "").strip()
        if official and _matches_parent_residual(text, official):
            return True
    return False


def money(value: float | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def money_sum(values: list[float | Decimal]) -> Decimal:
    return sum((money(value) for value in values), Decimal(0))


def same_money(left: float | Decimal, right: float | Decimal) -> bool:
    # 亿元口径下仅吸收浮点表示误差，不吸收披露舍入或实际未覆盖金额。
    return abs(money(left) - money(right)) <= Decimal("1e-12")


def read_annual_parent_mapping(path: Path, ticker: str) -> list[dict[str, Any]]:
    data = load_json(path)
    if not isinstance(data, dict) or str(data.get("ticker") or "").casefold() != ticker.casefold():
        raise SchemaError([f"年度映射文件的 ticker 须与当前公司 {ticker} 一致"])
    mappings = data.get("annual_parent_mapping")
    if not isinstance(mappings, list) or not mappings:
        raise SchemaError(["年度映射文件须包含非空 annual_parent_mapping 列表"])
    return mappings


def missing_parent_years(rows: list[dict[str, Any]], periods: list[str], parents: list[str]) -> dict[str, list[str]]:
    missing = {}
    for parent in parents:
        years = [year for year in periods if official_row_amount(rows, year, parent) is None]
        if years:
            missing[parent] = years
    return missing


def annual_parent_rows(
    rows: list[dict[str, Any]],
    periods: list[str],
    parents: list[str],
    mappings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """保留原始披露行，补上名称等价行或带来源的逐年归并行。"""
    explicit = {}
    for item in mappings or []:
        if not isinstance(item, dict):
            raise SchemaError(["annual_parent_mapping 每条须为对象"])
        parent, year = item.get("parent"), item.get("year")
        names, evidence = item.get("source_rows"), item.get("evidence")
        disclosed_zero = item.get("disclosed_zero", False)
        special = "comparative_amount" in item or item.get("prelisting_zero") is True
        if (parent not in parents or year not in periods or not isinstance(names, list)
                or type(disclosed_zero) is not bool
                or (not special and bool(names) == disclosed_zero)
                or (special and (names or disclosed_zero or year == periods[-1]
                                or ("comparative_amount" in item and item.get("prelisting_zero"))))
                or any(not isinstance(name, str) or not name.strip() for name in names)
                or len(names) != len(set(names)) or not isinstance(evidence, str) or not evidence.strip()):
            raise SchemaError([f"{year} {parent} 年度映射须提供原始分部行或披露零收入，并注明口径依据"])
        if (year, parent) in explicit:
            raise SchemaError([f"{year} {parent} 年度映射重复"])
        explicit[year, parent] = item

    resolved = list(rows)
    for year in periods:
        source_rows: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if not row.get("is_total") and str(row.get("period") or "")[:4] == year[:4]:
                source_rows.setdefault(str(row.get("name") or "").strip(), []).append(row)
        used = set(parents) & source_rows.keys()
        reserved = {
            name for (mapped_year, _), item in explicit.items() if mapped_year == year
            for name in item["source_rows"]
        }
        for parent in parents:
            mapping = explicit.get((year, parent))
            if mapping and ("comparative_amount" in mapping or mapping.get("prelisting_zero") is True):
                prelisted = mapping.get("prelisting_zero") is True
                amount = mapping.get("comparative_amount", 0)
                if type(amount) not in (int, float) or not money(amount).is_finite() or (prelisted and parent in source_rows):
                    raise SchemaError([f"{year} {parent} 的比较披露或首次列示前置零无效"])
                resolved.append({"name": parent, "period": year, "revenue_yi": money(amount),
                                 "effective_comparative": True, "prelisting_zero": prelisted,
                                 "mapping_evidence": mapping["evidence"], "source_rows": [],
                                 "allocate_children": mapping.get("allocate_children") is True})
                continue
            if parent in source_rows:
                if mapping and mapping["source_rows"] != [parent]:
                    raise SchemaError([f"{year} {parent} 已有同名年报行，年度映射不能覆盖原值"])
                continue
            if mapping:
                names = mapping["source_rows"]
            else:
                # 仅接受末尾「业务」字样的唯一变化。不猜测业务范围变化。
                base = parent.removesuffix("业务")
                names = [name for name in source_rows if name.removesuffix("业务") == base]
                if not base or len(names) != 1 or names[0] in used or names[0] in reserved:
                    continue
                if sum(other.removesuffix("业务") == base for other in parents) != 1:
                    continue
            if any(len(source_rows.get(name, [])) != 1 or name in used for name in names):
                raise SchemaError([f"{year} {parent} 年度映射的原始行缺失、重名或已计入其他父项"])
            inputs = [source_rows[name][0] for name in names]
            amounts = [_row_amount(row) for row in inputs]
            if any(amount is None for amount in amounts):
                if mapping:
                    raise SchemaError([f"{year} {parent} 年度映射的原始行缺金额"])
                continue
            used.update(names)
            resolved.append({
                "name": parent, "period": year, "revenue_yi": money_sum(amounts),
                "source_rows": names,
                "mapping_evidence": mapping["evidence"] if mapping else "同年唯一对应行，仅相差「业务」后缀",
            })
    return resolved


def is_disclosed_child(
    rows: list[dict[str, Any]], year: str, name: str, parent: str, amount: float
) -> bool:
    own = official_row_amount(rows, year, name)
    if own is not None:
        return same_money(own, amount)
    # 例如「手机×AIoT-智能手机」。短名须在历史披露中实际出现。
    qualified = re.split(r"[-：:]", parent)[-1].strip() == name
    anchor = official_row_amount(rows, year, parent)
    return qualified and anchor is not None and same_money(anchor, amount) and any(
        row.get("name") == name and not row.get("is_total") for row in rows
    )


def has_company_residual(
    segs: list[dict[str, Any]],
    official_parents: list[str] | tuple[str, ...] | None = None,
) -> bool:
    parents = [str(item).strip() for item in (official_parents or []) if str(item).strip()]
    for seg in segs:
        parent = str(seg.get("parent") or "").strip()
        if parent:
            continue
        name = str(seg.get("name") or "").strip()
        if is_residual_name(name, parent="", official_parents=parents):
            return True
    return False


def resolve_unsupported_children(
    segments: list[dict[str, Any]],
    periods: list[str],
    official_rows: list[dict[str, Any]],
    official_parents: list[str],
    *,
    last_total: float = 0.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """删去全历史兜底零；整个父项无有效具名子项时恢复年报父项。"""
    parents = set(official_parents)
    unresolved = [
        seg for seg in segments if unsupported_zero_history(seg, periods)
        and not (seg.get("parent") in parents and seg["name"] != seg["parent"]
                 and is_residual_name(seg["name"], parent=seg["parent"]))
    ]
    for seg in unresolved:
        parent = str(seg.get("parent") or "")
        if parent not in parents or seg["name"] == parent:
            raise SchemaError([f"{seg['name']} 历史全为兜底零且无法退回有效年报父项，须补齐证据"])
    out = list(segments)
    decisions = []
    for parent in official_parents:
        dropped = [seg for seg in unresolved if seg.get("parent") == parent]
        members = [seg for seg in out if seg.get("parent") == parent]
        drop_names = {seg["name"] for seg in dropped}
        supported = [seg for seg in members if seg["name"] not in drop_names
                     and seg["name"] != parent and not is_residual_name(seg["name"], parent=parent)]
        amounts = {year: official_row_amount(official_rows, year, parent) for year in periods}
        # 当具名子项只用了整个父项的金额，或同年其余子项都缺数，收回到有证据的父级。
        parent_proxy = any(
            amount and same_money(seg["historical_revenue"][year], amount)
            and not is_disclosed_child(official_rows, year, seg["name"], parent, seg["historical_revenue"][year])
            and all(other is seg or (other["historical_revenue"][year] == 0
                    and (other.get("data_quality") or {}).get(year) == "兜底") for other in supported)
            for year, amount in amounts.items() for seg in supported
        )
        if not dropped and not parent_proxy:
            continue
        collapse = not supported or parent_proxy
        if not collapse:
            out = [seg for seg in out if seg["name"] not in drop_names]
            decisions.append({"parent": parent, "removed": sorted(drop_names), "collapsed": False,
                              "parent_proxy": False})
            continue
        missing = [year for year, amount in amounts.items() if amount is None]
        if missing:
            raise SchemaError([f"{parent} 缺少年报父项历史收入（{', '.join(missing)}），暂不能整组退回。"
                               "请按锁定分部重估各年收入，使用旧口径收入、历史份额或实际量价，"
                               "在 why 中说明来源、分配方法及算式。依据不足时指出具体缺项。"])
        drop_names.update(seg["name"] for seg in members if seg["name"] != parent)
        revenues = {year: float(amount) for year, amount in amounts.items()}
        replacement = {
            "name": parent, "parent": parent, "预测方法": "",
            "historical_revenue": revenues,
            "data_quality": {year: "直接披露" for year in periods},
            "historical_basis": {year: f"取 {year} 年报「{parent}」及已核实的比较披露。" for year in periods},
            "source_refs": list(dict.fromkeys(ref for seg in members for ref in seg.get("source_refs") or [])),
            "revenue_share_latest": revenues[periods[-1]] / last_total if last_total else None,
            "note": "[直接披露] 子项缺少可独立核对的历史收入，恢复年报父项",
        }
        next_rows = []
        inserted = False
        for seg in out:
            if seg.get("parent") == parent:
                if not inserted:
                    next_rows.append(replacement)
                    inserted = True
            elif seg["name"] not in drop_names:
                next_rows.append(seg)
        out = next_rows
        decisions.append({"parent": parent, "removed": sorted(drop_names), "collapsed": True,
                          "parent_proxy": parent_proxy})
    return out, decisions


def plug_parent_residuals(
    segments: list[dict[str, Any]],
    periods: list[str],
    official_rows: list[dict[str, Any]],
    official_parents: list[str] | tuple[str, ...] | None = None,
    *,
    last_total: float = 0.0,
    closed_parents: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """具名子项不等于年报父项时，按精确差额补一行父口径其他。相等则不留这行。"""
    years = [str(period) for period in periods]
    parents = [str(item).strip() for item in (official_parents or []) if str(item).strip()]
    if closed_parents:
        segments = [
            {**row, **{key: dict(row.get(key) or {}) for key in ("historical_revenue", "data_quality", "historical_basis")}}
            if row.get("parent") in closed_parents else row
            for row in segments
        ]
    plugs: dict[str, dict[str, Any]] = {}
    drop_names: set[str] = set()
    added: list[str] = []
    for parent in parents:
        members = [seg for seg in segments if str(seg.get("parent") or "").strip() == parent]
        direct = next((seg for seg in members if seg["name"] == parent), None)
        named = [
            seg
            for seg in members
            if str(seg.get("name") or "").strip() != parent
            and not is_residual_name(
                str(seg.get("name") or ""),
                parent=parent,
                official_parents=parents,
            )
        ]
        residuals = [seg for seg in members if seg is not direct and seg not in named]
        if direct:
            if named:
                raise SchemaError([f"{parent} 同时列有年报父项和具名子项，须选一种加总口径"])
            covered = False
            for year in years:
                anchor = official_row_amount(official_rows, year, parent)
                amount = direct["historical_revenue"].get(year)
                if anchor is not None and amount is not None and same_money(anchor, amount):
                    covered = True
                    continue
                if any(seg["historical_revenue"].get(year) != 0 for seg in residuals):
                    raise SchemaError([f"{year} {parent} 父项覆盖未确认，无法重算父项残差"])
            if covered:
                drop_names.update(seg["name"] for seg in residuals)
            continue
        if not named:
            continue
        gaps: dict[str, float] = {}
        quality: dict[str, str] = {}
        basis: dict[str, str] = {}
        uncovered = False
        complete = True
        has_official = False
        for year in years:
            revenues = [(seg.get("historical_revenue") or {}).get(year) for seg in named]
            if any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in revenues):
                complete = False
                break
            official_amt = official_row_amount(official_rows, year, parent)
            if official_amt is None:
                proposed = [seg for seg in residuals if seg["historical_revenue"].get(year)]
                if not proposed:
                    gaps[year] = 0.0
                    quality[year] = "兜底"
                    basis[year] = "该年度无同口径父项金额，未计入已核实的差额。"
                    continue
                row = proposed[0]
                amount = row["historical_revenue"][year]
                tag = (row.get("data_quality") or {}).get(year)
                reason = (row.get("historical_basis") or {}).get(year) or ""
                if len(proposed) != 1 or amount < 0 or tag not in {"推算", "倒推", "有据可查"} or not reason.strip():
                    raise SchemaError([f"{year} {parent} 缺少同口径父项。非零子项差额须有可追溯的取数或推算依据。"])
                gaps[year] = amount
                quality[year] = tag
                basis[year] = reason
                uncovered = True
                continue
            has_official = True
            named_sum = money_sum(revenues)
            gap = official_amt - named_sum
            if same_money(gap, 0):
                gap = Decimal(0)
            if gap and parent in (closed_parents or set()):
                adjustable = [
                    seg for seg in named if (seg.get("data_quality") or {}).get(year) in {"推算", "倒推"}
                    and money(seg["historical_revenue"][year]) + gap >= 0
                ]
                if not adjustable:
                    raise SchemaError([f"{year} {parent} 子项合计差额 {gap}，请调整组内推算金额"])
                adjusted = adjustable[-1]
                amount = money(adjusted["historical_revenue"][year]) + gap
                adjusted["historical_revenue"][year] = float(amount)
                reason = adjusted["historical_basis"].get(year, "")
                adjusted["historical_basis"][year] = f"{reason}；按父项 {official_amt} 分配组内差额 {gap}"
                if year == years[-1] and last_total:
                    adjusted["revenue_share_latest"] = float(amount) / last_total
                gap = Decimal(0)
            if gap < 0:
                raise SchemaError([f"{year} {parent} 子项加总 {named_sum} 超过年报父项 {official_amt}"])
            gaps[year] = float(gap)
            quality[year] = "倒推"
            basis[year] = f"{year} 年报「{parent}」收入减去同年已列子项收入。"
            if gap != 0:
                uncovered = True
        if not complete or not has_official:
            continue
        for seg in members:
            name = str(seg.get("name") or "").strip()
            if name != parent and is_residual_name(name, parent=parent, official_parents=parents):
                drop_names.add(name)
        if not uncovered:
            continue
        name = parent_residual_name(parent)
        if not any(str(seg.get("name") or "").strip() == name for seg in members):
            added.append(name)
        last = years[-1]
        amount = gaps.get(last)
        plugs[parent] = {
            "name": name,
            "parent": parent,
            "预测方法": "",
            "historical_revenue": gaps,
            "data_quality": quality,
            "historical_basis": basis,
            "source_refs": list(named[0].get("source_refs") or []),
            "revenue_share_latest": float(amount) / last_total if last_total and amount is not None else None,
            "note": "[倒推]",
        }
    if not plugs and not drop_names:
        return segments, []
    kept = [seg for seg in segments if str(seg.get("name") or "").strip() not in drop_names]
    if not plugs:
        return kept, []
    last_index = {
        parent: max(i for i, seg in enumerate(kept) if str(seg.get("parent") or "").strip() == parent)
        for parent in plugs
    }
    out: list[dict[str, Any]] = []
    for i, seg in enumerate(kept):
        out.append(seg)
        for parent, row in plugs.items():
            if last_index[parent] == i:
                out.append(row)
    return out, added


def _row_amount(row: dict[str, Any]) -> Decimal | None:
    stored = row.get("revenue_yi")
    if isinstance(stored, Decimal):
        return stored
    raw = parse_amount_decimal(row.get("revenue_raw"))
    return raw if raw is not None else parse_amount_decimal(stored)


def official_row_amount(rows: list[dict[str, Any]], year: str, name: str) -> Decimal | None:
    amounts = []
    comparatives = []
    for row in rows:
        if row.get("is_total"):
            continue
        period = str(row.get("period") or "")
        if period[:4] != year[:4]:
            continue
        if str(row.get("name") or "").strip() != name:
            continue
        amount = _row_amount(row)
        if amount is not None:
            (comparatives if row.get("effective_comparative") else amounts).append(amount)
    amounts = comparatives or amounts
    return amounts[0] if amounts and all(same_money(value, amounts[0]) for value in amounts) else None


QTY_HINTS = ("出货", "单价", "ASP", "销量", "万只", "shipment")
GROWTH_HINTS = ("增速", "同比")
MARKET_HINTS = ("市场规模", "渗透率", "市占率")
ORDER_HINTS = ("在手订单", "新签订单", "转化率")
STORE_HINTS = ("门店", "单店", "坪效", "店效")
USER_HINTS = ("订阅用户", "用户数", "单用户", "ARPU", "付费用户")
TRACE_GROUPS = (
    ("qty", QTY_HINTS),
    ("growth", GROWTH_HINTS),
    ("market", MARKET_HINTS),
    ("order", ORDER_HINTS),
    ("store", STORE_HINTS),
    ("user", USER_HINTS),
)
CALIBER_RULES = (
    "阅读公司披露和可核实的外部研究，说明公司如何取得收入、承担成本和风险。"
    "比较可选拆分口径，选择能解释经营变化、跨期可比、互不重复并能与合并报表对账的一套主口径。"
    "说明哪些对象需要独立预测，哪些只需计算或用于验证。"
    "列明重要性、来源、未拆理由、跨年变化及历史缺口。不要为达到固定数量而拆分。"
    "若某部分对利润影响显著，即使收入占比小也要说明。"
    "若将多家近似表述合并命名，在 source_terms 填入切片原文出现过的原词以便回指。"
    "每条挂回一个已披露父口径。仅在早期年份出现、近期已合并并不再单列的旧子项不要拆出。"
    "公司营业收入和父口径之间的差额进「其他」。没有更细披露就停在已披露行。"
    "这份名单须在历史回填后验证。"
)
BLOCKED_KEYS = (
    "historical_revenue",
    "final_forecast",
    "fill_method",
    "consensus",
    "institution_estimates",
)


def require_split_plan(
    payload: dict,
    *,
    hits: list[dict[str, Any]] | None = None,
    official_rows: list[dict[str, Any]] | None = None,
) -> dict:
    errors = [f"拆分步不得出口 {key}" for key in BLOCKED_KEYS if key in payload]
    canonical = normalize_split_plan(payload)
    errors.extend(validate_split_plan(canonical, hits=hits, official_rows=official_rows))
    if errors:
        raise SchemaError(errors)
    return canonical


def normalize_split_plan(raw: dict) -> dict:
    official_parents = [
        str(name).strip() for name in (raw.get("official_parents") or []) if str(name).strip()
    ]
    segs = []
    for item in raw.get("segments") or []:
        if not isinstance(item, dict):
            continue
        row: dict[str, Any] = {
            "name": str(item.get("name") or "").strip(),
            "parent": str(item.get("parent") or "").strip(),
        }
        terms = [str(t).strip() for t in (item.get("source_terms") or []) if str(t).strip()]
        if terms:
            row["source_terms"] = terms
        segs.append(row)
    plan = {
        "company": raw.get("company") or "",
        "ticker": raw.get("ticker") or "",
        "ts": raw.get("ts") or "",
        "caliber": raw.get("caliber") or "official",
        "official_parents": official_parents,
        "segments": segs,
    }
    if "annual_parent_mapping" in raw:
        plan["annual_parent_mapping"] = raw["annual_parent_mapping"]
    if raw.get("closed_parents"):
        plan["closed_parents"] = list(dict.fromkeys(raw["closed_parents"]))
    return plan


def validate_split_plan(
    payload: dict,
    *,
    hits: list[dict[str, Any]] | None = None,
    official_rows: list[dict[str, Any]] | None = None,
) -> list[str]:
    errors: list[str] = []
    if payload.get("caliber") not in PLAN_CALIBERS:
        errors.append(f"caliber 必须是 official 或 drilled，实际 {payload.get('caliber')}")
    segs = payload.get("segments") or []
    if not segs:
        errors.append("拆分候选至少保留一个分部")
    names = [str(seg.get("name") or "") for seg in segs]
    if names and len(names) != len(set(names)):
        errors.append("分部名称重复")
    parents = list(payload.get("official_parents") or [])
    parent_set = set(parents)
    segment_names = {str(seg.get("name") or "").strip() for seg in segs if str(seg.get("name") or "").strip()}
    known_parents = parent_set | segment_names
    for parent in payload.get("closed_parents") or []:
        if parent not in known_parents or not any(
            row["parent"] == parent and row["name"] != parent
            and not is_residual_name(row["name"], parent=parent) for row in segs
        ):
            errors.append(f"{parent} 没有可完整承接父项的具名子项")
    hist_official = {
        str(row.get("name") or "").strip()
        for row in (official_rows or [])
        if isinstance(row, dict) and str(row.get("name") or "").strip() and not row.get("is_total")
    }
    if segs and all(
        is_residual_name(str(seg.get("name") or ""), parent=str(seg.get("parent") or ""), official_parents=parents)
        for seg in segs
    ):
        errors.append("拆分名单不能只有其他，至少保留一条具名主营业务")
    for seg in segs:
        name = str(seg.get("name") or "")
        parent = str(seg.get("parent") or "")
        terms = [str(t).strip() for t in (seg.get("source_terms") or []) if str(t).strip()]
        residual = is_residual_name(name, parent=parent, official_parents=parents)
        if not name:
            errors.append("分部缺 name")
            continue
        if hits is not None and not residual and name not in parent_set and name not in hist_official:
            if not _name_mentioned(name, hits, source_terms=terms):
                errors.append(f"{name} 切片里没有出现，不能写入拆分")
        if parent and known_parents and parent not in known_parents and name not in parent_set:
            errors.append(f"{name} parent {parent} 不在 official_parents")
    if payload.get("caliber") == "drilled" and all(
        name in parent_set or is_residual_name(name, parent=str(seg.get("parent") or ""), official_parents=parents)
        for name, seg in zip(names, segs)
    ):
        errors.append("caliber=drilled 但名单仍停在年报父口径")
    return errors


def line_traces(name: str, hits: list[dict[str, Any]]) -> list[str]:
    """已确认口径回查时，这一行在切片里碰到过哪些痕迹。"""
    found: list[str] = []
    if _hint_trace(name, hits, ("收入", "营收", "亿元", "占比")):
        found.append("income")
    for key, tokens in TRACE_GROUPS:
        if _hint_trace(name, hits, tokens):
            found.append(key)
    return found


def _name_mentioned(
    name: str,
    hits: list[dict[str, Any]],
    *,
    source_terms: list[str] | None = None,
) -> bool:
    candidates = [name.strip(), *(str(t).strip() for t in (source_terms or []) if str(t).strip())]
    candidates = [c for c in candidates if c]
    if not candidates:
        return False
    for hit in hits:
        blob = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
        specs = hit.get("specs") or []
        if any(needle in blob or needle in specs for needle in candidates):
            return True
    return False


def _hint_trace(name: str, hits: list[dict[str, Any]], tokens: tuple[str, ...]) -> bool:
    needle = name.strip()
    if not needle:
        return False
    for hit in hits:
        blob = f"{hit.get('title') or ''} {hit.get('snippet') or ''}"
        specs = hit.get("specs") or []
        if needle not in blob and needle not in specs:
            continue
        if any(token in blob for token in tokens):
            return True
    return False


def hit_traces(text: str) -> list[str]:
    blob = str(text or "")
    return [key for key, tokens in TRACE_GROUPS if any(token in blob for token in tokens)]
