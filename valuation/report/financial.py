"""P/B 估值底稿（research_dossier.md）与供批处理读取的快照（snapshot.json）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from valuation.forecast.financial.schema import SCHEMA_VERSION, is_finite_number
from valuation.shared.io import artifacts_dir, dump_json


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
        "business_type": "financial",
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
        "as_of": results.get("valuation_date"),
        "forecast_periods": [f"{year}E" for year in results.get("forecast_years") or []],
        "display": {
            "rating": summary.get("rating") or "",
            "target_price": summary.get("target_price"),
        },
    }
    path = artifacts_dir(run_dir) / "snapshot.json"
    dump_json(path, snapshot)
    return path


def write_pb_dossier(
    run_dir: Path,
    *,
    inputs: dict[str, Any],
    research: dict[str, Any],
    forecast: dict[str, Any],
    offline: bool = False,
    results: dict[str, Any],
) -> Path:
    """交给共用分析师校验八章正文并提取封面。"""
    from valuation.report.research_dossier.analyst_agent import compile_pb_dossier

    write_pb_snapshot(run_dir, inputs=inputs, results=results)
    return compile_pb_dossier(run_dir, inputs, research, forecast, results, offline=offline)

