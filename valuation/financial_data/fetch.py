from __future__ import annotations

from valuation.shared.io import evidence_dir

import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from valuation.financial_data.subjects import (
    ALIASES,
    BALANCE_FILL,
    BALANCE_ORDER,
    CORE_BALANCE,
    CORE_INCOME,
    INCOME_COMBINE,
    INCOME_FILL,
    INCOME_ORDER,
    INCOME_ZERO_IF_ABSENT,
    SOURCE_RANK,
    ZERO_IF_ABSENT,
)
from valuation.shared.io import dump_json, logs_dir, runtime_dir
from valuation.comein.comein import ComeinClient

_UNIT = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(万亿|亿元|亿|万元|万|元|%)?\s*$"
)
_SKIP_NAME = re.compile(r"同比|环比|占比|占.+比重|增长率")
_LAYER_TOL = 0.01


def fetch_facts(run_dir: Path, *, ticker: str, company: str, dcf: bool = False,
                mcp=None, model=None) -> dict[str, Any]:
    from contextlib import nullcontext
    from valuation.financial_data.company_info import MARKET_QUOTE_FIELDS, build_company_info
    from valuation.financial_data.foreign import decode_financials, attach_market, report_metadata
    from valuation.financial_data.disclosure_agent import merge_rows, supplement
    from valuation.financial_data.statements import canonical_code, fetch_missing_statements, fetch_statements, request, select_rows
    from valuation.financial_data.validate import model_questions
    from valuation.shared.markets import market_of

    market_type = market_of(ticker)
    code = canonical_code(ticker)
    directory = evidence_dir(run_dir)
    prior = runtime_dir(run_dir) / "financial_data" / "as_of.json"
    from valuation.shared.io import load_json
    as_of = load_json(prior)["date"] if prior.is_file() else datetime.now().date().isoformat()
    dump_json(prior, {"date": as_of})
    metadata = {}
    with (ComeinClient() if mcp is None else nullcontext(mcp)) as api:
        price = request(api, "pricePerformance", {"queries": [code], "include": list(MARKET_QUOTE_FIELDS)},
                        directory / "financial_data", as_of)
        raw = fetch_statements(api, run_dir, ticker, as_of)
        rows = select_rows(raw, ticker, as_of)
        if raw.get("data") and not rows:
            raw = fetch_statements(api, run_dir, ticker, as_of, queries=[code])
            rows = select_rows(raw, ticker, as_of)
        dump_json(directory / "financial_data" / "statement_filter.json", {
            "requested_code": code,
            "raw_rows": len(raw.get("data") or []),
            "matched_rows": len(rows),
            "dropped": max(0, len(raw.get("data") or []) - len(rows)),
        })
        quote = next((r for r in price.get("data") or []
                      if canonical_code((r.get("standardized_info") or {}).get("stockFullCode")) == code), {})
        matched_price = {"data": [quote] if quote else []}
        try:
            details = request(api, "get_stock_details", {"queries": [code],
                              "include": ["standardized_info", "market_value", "industry_concepts", "management", "business_profile"]},
                              directory / "financial_data", as_of)
        except Exception as exc:
            dump_json(directory / "stock_details_error.json", {"error": str(exc)})
            details = {}

        def decode():
            if market_type == "A":
                return decode_a(rows, ticker=ticker, company=company, as_of=as_of)
            return decode_financials([{"code": 0, "data": rows}], ticker=ticker, company=company,
                                     metadata=metadata, as_of=as_of, allow_partial=True)

        payload = decode()
        std = quote.get("standardized_info") or {}
        if market_type == "US" and not (std.get("ordinarySharesPerADS") or std.get("adsRatio") or std.get("isADR") is False):
            last_year = payload["hist_periods"][-1]
            hits = request(api, "searchAnnouncementReport", {
                "fullCode": code, "labelList": last_year,
                "query": "Securities registered Title of each class Trading symbol Common Stock ordinary shares ADS each representing",
                "topK": 4}, directory / "financial_data", as_of)
            from valuation.research.agent_tools import _biz_date
            metadata = report_metadata([doc for doc in hits if 0 < len(_biz_date(doc.get("businessTime"))) and
                                        _biz_date(doc.get("businessTime"))[:10] <= as_of] if isinstance(hits, list) else [],
                                       ticker=ticker, fiscal_year=last_year[:4])
        attach_market(payload, matched_price, metadata)
        if market_type != "A":
            labels = next(((row.get("industry_concepts") or {}) for row in details.get("data", [])
                           if canonical_code(str((row.get("standardized_info") or {}).get("stockFullCode")
                                                 or (row.get("standardized_info") or {}).get("stock_full_code") or "")) == code), {})
            foreign_sector = supported_financial_sector(labels)
        else:
            foreign_sector = None
        questions = model_questions(payload, rows, dcf=dcf)
        if questions:
            extra = fetch_missing_statements(api, run_dir, ticker, as_of, questions)
            if extra:
                rows.extend(row for row in extra if row not in rows)
                payload = decode()
                attach_market(payload, matched_price, metadata)
                questions = model_questions(payload, rows, dcf=dcf)
        dump_json(run_dir / "financial_data" / "questions.json", questions)
        additions = supplement(api, run_dir, ticker=ticker, company=company, as_of=as_of,
                               tasks=questions, model=model) if questions else []
        extracts = [row for row in additions if row.get("source") != "估算"]
        estimates = [row for row in additions if row.get("source") == "估算"]
        if extracts:
            merge_rows(rows, extracts, ticker)
            ratio = next((float(row["value"]) for row in extracts if row["field"] == "每交易单位普通股数"), None)
            if ratio is not None:
                metadata["ordinary_per_quote"] = ratio
                matched_price = {"data": [{**quote, "standardized_info": {
                    **std, "ordinarySharesPerADS": ratio
                }}]}
            payload = decode()
        from valuation.financial_data.selected import apply_selected_to_facts, load_selected, save_selected
        if estimates:
            save_selected(run_dir, estimates)
        selected = load_selected(run_dir)
        ratio = next((float(row["numeric"]) for row in selected
                      if row.get("field") == "每交易单位普通股数" and row.get("numeric") is not None), None)
        if ratio is not None:
            metadata["ordinary_per_quote"] = ratio
        attach_market(payload, matched_price, metadata)
        if selected:
            apply_selected_to_facts(payload, selected)
        if foreign_sector:
            payload["foreign_financial_sector"] = foreign_sector
        payload["model_gaps"] = model_questions(payload, rows, dcf=dcf)
        payload["company_info"] = build_company_info(details, matched_price, ticker=ticker, company=company)
        from valuation.financial_data.statements import attach_statements
        attach_statements(payload, rows, additions, run_dir)
        return payload


def supported_financial_sector(labels):
    """只在证券详情确认金融二三级分类时使用财务展示路径。"""
    classification = " ".join(
        str(labels.get(key) or "")
        for key in ("level2_industry", "level3_industry", "concepts", "company_name")
    ).lower()
    for sector, terms in {
        "bank": ("银行", "銀行", "bank"),
        "insurance": ("保险", "保險", "insurance"),
        "broker": ("证券", "證券", "券商", "capital markets", "broker"),
    }.items():
        if any(term in classification for term in terms):
            return sector
    return None


def decode_a(records, *, ticker, company, as_of):
    by_year = _index_by_year(records)
    end = max(by_year, default=int(as_of[:4]) - 1)
    hist_years = list(range(end - 2, end + 1))
    for year in hist_years:
        by_year.setdefault(year, {})
    hist_periods = [f"{y}A" for y in hist_years]
    last = hist_years[-1]
    forecast_periods = [f"{last + 1}E", f"{last + 2}E", f"{last + 3}E"]

    notes: dict[str, str] = {}
    income: dict[str, list[float | None]] = {}
    for label in [*CORE_INCOME, "普通股股东净利润"]:
        income[label] = [_require_income(by_year, y, label, notes) for y in hist_years]

    balance: dict[str, list[float | None]] = {}
    for label in CORE_BALANCE:
        balance[label] = [_require_balance(by_year, y, label, notes) for y in hist_years]

    income["历史加权平均股本_百万股"] = []
    other_op = []
    for i, year in enumerate(hist_years):
        direct = _lookup(by_year[year], "历史加权平均股本_百万股")
        profit, eps = income["普通股股东净利润"][i], income["EPS"][i]
        # EPS 的分子是普通股股东利润。未核实该分子时保留缺失。
        shares = direct if direct is not None else profit * 100 / eps if profit is not None and eps else None
        income["历史加权平均股本_百万股"].append(shares if shares is not None and shares > 0 else None)
        values = [income[key][i] for key in ("息税前利润", "毛利", "销售费用", "管理费用", "研发费用")]
        other_op.append(round(values[0] - values[1] + sum(values[2:]), 6) if None not in values else None)

    _fill_optional(income, INCOME_FILL, by_year, hist_years)
    _fill_optional(balance, BALANCE_FILL, by_year, hist_years)
    _compact_income(income, len(hist_years), notes)
    _compact_balance(balance, len(hist_years), notes)
    optional_missing = _optional_gaps(income, balance, hist_years)
    payload = {
        "company": company,
        "ticker": ticker,
        "full_code": ticker,
        "source": "mcp",
        "as_of": as_of,
        "hist_periods": hist_periods,
        "forecast_periods": forecast_periods,
        "unit": "亿元",
        "income": income,
        "balance": balance,
        "market": {},
        "market_type": "A",
        "currency": "CNY",
        "report_dates": {p: f"{y}-12-31" for p, y in zip(hist_periods, hist_years) if by_year[y]},
        "pnl_convention": "FinExp_below_Opex",
        "other_op_income": other_op,
        "notes": notes,
        "interim": _interim_a(records),
        "coverage": {
            "income_rows": len(income),
            "balance_rows": len(balance),
            "optional_missing": optional_missing,
        },
    }
    return payload


def _interim_a(records):
    interim = {}
    for period in sorted({r.get("reportPeriod") for r in records if r.get("reportPeriod")}):
        if not re.fullmatch(r"\d{4}Q[123]", period):
            continue
        matching = [{**row, "reportPeriod": period[:4] + "Q4"} for row in records if row.get("reportPeriod") == period]
        year = int(period[:4])
        values = _index_by_year(matching).get(year, {})
        interim[period] = {
            "report_date": matching[0]["reportDate"],
            "income": {name: _lookup(values, name) for name in CORE_INCOME},
            "balance": {name: _lookup(values, name) for name in CORE_BALANCE},
        }
    return interim


def _first_number(payload: Any, keys: tuple[str, ...]) -> float | None:
    lowered = {key.lower() for key in keys}
    if isinstance(payload, dict):
        for key, raw in payload.items():
            if str(key).lower() in lowered:
                parsed = parse_plain(raw)
                if parsed is not None:
                    return parsed
            if isinstance(raw, (dict, list)):
                nested = _first_number(raw, keys)
                if nested is not None:
                    return nested
        name = str(payload.get("name") or payload.get("indicator") or "").lower()
        if name in lowered or any(key in name for key in lowered):
            return parse_plain(payload.get("value") or payload.get("val"))
    if isinstance(payload, list):
        for item in payload:
            parsed = _first_number(item, keys)
            if parsed is not None:
                return parsed
    return None


def parse_plain(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text in {"无数据", "NaN", "nan", "--", "-"}:
        return None
    matched = _UNIT.match(text)
    if not matched:
        return None
    return float(matched.group(1))


def parse_amount(value: Any) -> float | None:
    amount = parse_amount_decimal(value)
    return float(amount) if amount is not None else None


def parse_amount_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    text = str(value).strip().replace(",", "")
    if not text or text in {"无数据", "NaN", "nan", "--", "-"}:
        return None
    matched = _UNIT.match(text)
    if not matched:
        return None
    number = Decimal(matched.group(1))
    unit = matched.group(2) or ""
    if unit == "万亿":
        return number.scaleb(4)
    if unit in {"万", "万元"}:
        return number.scaleb(-4)
    if unit == "元":
        return number.scaleb(-8)
    return number


def _index_by_year(records: list[dict[str, Any]]) -> dict[int, dict[str, tuple[int, float, str]]]:
    out: dict[int, dict[str, tuple[int, float, str]]] = {}
    for row in sorted(records, key=lambda r: str(r.get("publishDate") or ""), reverse=True):
        if not _is_annual(row):
            continue
        year = _row_year(row)
        if year is None:
            continue
        bucket = out.setdefault(year, {})
        for ind in row.get("indicators") or []:
            if not isinstance(ind, dict):
                continue
            name = str(ind.get("name") or "").strip()
            source = str(ind.get("source") or "")
            raw = ind.get("value")
            if source == "公告复核":
                from valuation.financial_data.foreign import quantity
                kind = "shares" if name == "历史加权平均股本_百万股" else "eps" if name in {"EPS", "基本每股收益"} else "amount"
                number = quantity(raw, kind=kind)
            elif name in {"基本加权平均股数", "加权平均普通股股数", "Weighted average shares basic"}:
                from valuation.financial_data.foreign import quantity
                number = quantity(raw, kind="shares")
                name = "历史加权平均股本_百万股"
                source = "利润表"
            else:
                number = parse_amount(raw)
            if not name or number is None or _SKIP_NAME.search(name):
                continue
            if source == "财务指标" and name not in {"毛利", "息税前利润"}:
                continue
            if source not in SOURCE_RANK:
                continue
            rank = SOURCE_RANK[source]
            prev = bucket.get(name)
            if prev is None or rank < prev[0]:
                bucket[name] = (rank, number, source)
    return out


def _is_annual(row: dict[str, Any]) -> bool:
    period = str(row.get("reportPeriod") or "")
    report_date = str(row.get("reportDate") or "")
    kind = str(row.get("type") or "")
    if kind and kind != "当年累计":
        return False
    if period.endswith("Q4"):
        return True
    return report_date.endswith("-12-31")


def _row_year(row: dict[str, Any]) -> int | None:
    report_date = str(row.get("reportDate") or "")
    if len(report_date) >= 4 and report_date[:4].isdigit():
        return int(report_date[:4])
    period = str(row.get("reportPeriod") or "")
    if len(period) >= 4 and period[:4].isdigit():
        return int(period[:4])
    return None


def _lookup(fields: dict[str, tuple[int, float, str]], label: str) -> float | None:
    best: tuple[int, float] | None = None
    for alias in ALIASES.get(label, [label]):
        hit = fields.get(alias)
        if hit is None:
            continue
        if best is None or hit[0] < best[0]:
            best = (hit[0], hit[1])
    return None if best is None else best[1]


def _require_income(
    by_year: dict[int, dict[str, tuple[int, float, str]]],
    year: int,
    label: str,
    notes: dict[str, str],
) -> float | None:
    fields = by_year[year]
    value = _lookup(fields, label)
    if value is not None:
        return value
    if label == "营业成本":
        revenue = _lookup(fields, "营业收入")
        gross = _lookup(fields, "毛利")
        if revenue is not None and gross is not None:
            notes.setdefault(label, "由营业收入 − 毛利派生（接口未返回营业成本行）")
            return round(revenue - gross, 6)
    if label == "毛利":
        revenue = _lookup(fields, "营业收入")
        cost = _lookup(fields, "营业成本")
        if revenue is not None and cost is not None:
            notes.setdefault(label, "由营业收入 − 营业成本派生")
            return round(revenue - cost, 6)
    if label == "息税前利润":
        op = _lookup(fields, "营业利润")
        fin = _lookup(fields, "财务费用")
        if op is not None and fin is not None:
            notes.setdefault(label, "由营业利润 + 财务费用近似")
            return round(op + fin, 6)
    if label == "少数股东损益":
        net = _lookup(fields, "净利润")
        parent = _lookup(fields, "归母净利润")
        if net is not None and parent is not None:
            notes.setdefault(label, "由净利润 − 归母净利润派生")
            return round(net - parent, 6)
    return None


def _require_balance(
    by_year: dict[int, dict[str, tuple[int, float, str]]],
    year: int,
    label: str,
    notes: dict[str, str],
) -> float | None:
    fields = by_year[year]
    value = _lookup(fields, label)
    if value is not None:
        return value
    if label == "营运资本":
        current_assets = _lookup(fields, "流动资产")
        current_liab = _lookup(fields, "流动负债")
        if current_assets is not None and current_liab is not None:
            notes.setdefault(label, "由流动资产合计 − 流动负债合计派生")
            return round(current_assets - current_liab, 6)
    return None


def _fill_optional(
    block: dict[str, list[float | None]],
    order: list[str],
    by_year: dict[int, dict[str, tuple[int, float, str]]],
    hist_years: list[int],
) -> None:
    for label in order:
        if label in block:
            continue
        vals = [_lookup(by_year[year], label) for year in hist_years]
        if any(v is not None for v in vals):
            block[label] = vals


def _compact_income(
    income: dict[str, list[float | None]],
    hist_n: int,
    notes: dict[str, str],
) -> None:
    for label, parts in INCOME_COMBINE.items():
        if _is_complete(income.get(label)):
            continue
        composed, used = _sum_available(income, parts)
        if composed is not None:
            income[label] = [old if old is not None else new for old, new in zip(
                income.get(label, [None] * hist_n), composed)]
            notes.setdefault(label, "由" + " + ".join(used) + "加总")
    _fill_absent_cells(income, INCOME_ZERO_IF_ABSENT, hist_n, notes)
    keep = set(INCOME_ORDER)
    for key in list(income):
        if key not in keep:
            del income[key]


def _compact_balance(
    balance: dict[str, list[float | None]],
    hist_n: int,
    notes: dict[str, str],
) -> None:
    if (
        not _is_complete(balance.get("非流动资产合计"))
        and _is_complete(balance.get("资产总计"))
        and _is_complete(balance.get("流动资产合计"))
    ):
        balance["非流动资产合计"] = [
            round(float(total) - float(current), 6)
            for total, current in zip(balance["资产总计"], balance["流动资产合计"])
        ]
        notes.setdefault("非流动资产合计", "由资产总计 − 流动资产合计派生")
    if (
        not _is_complete(balance.get("非流动负债合计"))
        and _is_complete(balance.get("总负债"))
        and _is_complete(balance.get("流动负债合计"))
    ):
        balance["非流动负债合计"] = [
            round(float(total) - float(current), 6)
            for total, current in zip(balance["总负债"], balance["流动负债合计"])
        ]
        notes.setdefault("非流动负债合计", "由总负债 − 流动负债合计派生")

    _fill_absent_cells(balance, ZERO_IF_ABSENT, hist_n, notes)

    if (
        not _is_complete(balance.get("归母股东权益"))
        and _is_complete(balance.get("股东权益合计"))
        and _is_complete(balance.get("少数股东权益"))
    ):
        balance["归母股东权益"] = [
            round(float(eq) - float(mi), 6)
            for eq, mi in zip(balance["股东权益合计"], balance["少数股东权益"])
        ]
        notes.setdefault("归母股东权益", "由股东权益合计 − 少数股东权益派生")

    if not _is_complete(balance.get("负债和股东权益总计")) and _is_complete(balance.get("总负债")) and _is_complete(balance.get("股东权益合计")):
        balance["负债和股东权益总计"] = [
            round(float(liab) + float(eq), 6)
            for liab, eq in zip(balance["总负债"], balance["股东权益合计"])
        ]
        if _is_complete(balance.get("资产总计")) and _series_close(
            balance["负债和股东权益总计"], balance["资产总计"]
        ):
            notes.setdefault("负债和股东权益总计", "总负债 + 股东权益合计，与资产总计勾稽")
        else:
            notes.setdefault("负债和股东权益总计", "由总负债 + 股东权益合计派生")

    keep = set(BALANCE_ORDER)
    for key in list(balance):
        if key not in keep:
            del balance[key]


def _sum_available(
    block: dict[str, list[float | None]],
    parts: list[str],
) -> tuple[list[float | None] | None, list[str]]:
    used = [name for name in parts if block.get(name)]
    if len(used) != len(parts):
        return None, []
    return [round(sum(values), 6) if None not in values else None
            for values in zip(*(block[name] for name in used))], used


def _fill_absent_cells(
    block: dict[str, list[float | None]],
    labels: frozenset[str],
    hist_n: int,
    notes: dict[str, str],
) -> None:
    for label in labels:
        series = list(block.get(label) or [])
        while len(series) < hist_n:
            series.append(None)
        series = series[:hist_n]
        had_gap = any(v is None for v in series)
        block[label] = series
        if had_gap:
            notes.setdefault(label, "缺失位留空，已有值保留")


def _is_complete(series: list[float | None] | None) -> bool:
    return bool(series) and all(v is not None for v in series)


def _series_close(left: list[float | None], right: list[float | None]) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(left, right):
        if a is None or b is None:
            return False
        if abs(a - b) > max(_LAYER_TOL, abs(b) * 1e-4):
            return False
    return True


def _optional_gaps(
    income: dict[str, list[float | None]],
    balance: dict[str, list[float | None]],
    hist_years: list[int],
) -> list[str]:
    gaps: list[str] = []
    wanted = [
        (INCOME_ORDER, income),
        (BALANCE_ORDER, balance),
    ]
    core = set(CORE_INCOME) | set(CORE_BALANCE) | {"历史加权平均股本_百万股"}
    for order, block in wanted:
        for label in order:
            if label in core:
                continue
            series = block.get(label)
            if not series or any(v is None for v in series):
                years = []
                if series:
                    years = [f"{hist_years[i]}A" for i, v in enumerate(series) if v is None]
                else:
                    years = [f"{y}A" for y in hist_years]
                gaps.append(f"{label} ({', '.join(years)})")
    return gaps


def _market_from_price(
    payload: Any, *, ticker: str, company: str
) -> tuple[dict[str, str], dict[str, float], str]:
    if not isinstance(payload, dict):
        raise SystemExit("pricePerformance 返回异常")
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        raise SystemExit(f"pricePerformance 无数据: {payload.get('msg') or payload.get('failures')}")
    row = rows[0] if isinstance(rows[0], dict) else {}
    info = row.get("standardized_info") or {}
    regular = row.get("regular_market") or {}
    mcap = row.get("market_value") or {}
    valuation = row.get("valuation") or {}
    price = parse_plain(regular.get("latestPrice"))
    shares = parse_plain(mcap.get("totalShare"))
    if price is None or shares is None:
        raise SystemExit("pricePerformance 缺少最新价或总股本")
    as_of = str(info.get("dataTime") or info.get("snapshotDate") or datetime.now().isoformat(timespec="seconds"))
    meta = {
        "name": str(info.get("stockShortName") or company),
        "full_code": str(info.get("stockFullCode") or ticker),
    }
    market = {
        "当前股价": price,
        "当前总股本_百万股": round(shares / 1e6, 6),
        "快照日期": str(info.get("snapshotDate") or as_of)[:10],
    }
    float_share = parse_plain(mcap.get("floatShare"))
    if float_share is not None:
        market["流通股本_百万股"] = round(float_share / 1e6, 6)
    pe = _first_number(valuation, ("peTtm", "PE_TTM", "pe_ttm", "peTTM", "ttmPe", "市盈率"))
    if pe is not None:
        market["PE_TTM"] = pe
    pb = _first_number(valuation, ("pb", "PB", "pbLatest", "市净率"))
    if pb is not None:
        market["PB"] = pb
    beta = _first_number(valuation, ("beta", "Beta", "BETA"))
    if beta is None:
        beta = _first_number(row, ("beta", "Beta", "BETA"))
    if beta is not None:
        market["Beta"] = beta
    return meta, market, as_of
