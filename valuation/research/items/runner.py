"""每个独立研究对象只从 run_item 走完简报、预测、校验和保存。"""
from __future__ import annotations

from valuation.research.items import brief_agent, forecast_agent
from valuation.research.items.schema import ItemSchemaError, validate_brief
from valuation.shared.io import dump_json, logs_dir


def _jsonable(value) -> bool:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return True
    if isinstance(value, list):
        return all(_jsonable(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _jsonable(item) for key, item in value.items())
    return False


def run_item(request: dict) -> dict:
    """第 6.2 节的唯一逐项入口。kind 只改变问题和预测方法。"""
    item_id = str(request["item_id"])
    run_dir = request["run_dir"]
    root = run_dir / "items" / item_id
    root.mkdir(parents=True, exist_ok=True)
    trace = logs_dir(run_dir) / "research" / item_id
    trace.mkdir(parents=True, exist_ok=True)
    dump_json(trace / "request.json", {
        key: value for key, value in request.items()
        if key not in {"run_dir", "model_box"} and _jsonable(value)
    })

    brief = brief_agent.prepare(request)
    validate_brief(brief)
    dump_json(root / "brief.json", brief)
    try:
        forecast = forecast_agent.prepare(request, brief)
    except ItemSchemaError as exc:
        result = {"item_id": item_id, "status": "forecast_rejected", "brief": brief, "forecast": None, "errors": exc.errors}
        dump_json(trace / "trace.json", {"status": result["status"], "errors": exc.errors})
        return result
    dump_json(root / "forecast.json", {k: v for k, v in forecast.items() if k != "line"})
    result = {"item_id": item_id, "status": "ok", "brief": brief, "forecast": forecast}
    details = {"status": "ok", "years": forecast.get("years")}
    if forecast.get("line", {}).get("prediction_origin"):
        details["prediction_origin"] = forecast["line"]["prediction_origin"]
        for key in ("evidence", "attempts", "search_rounds"):
            details[key] = forecast["line"].get(key)
    dump_json(trace / "trace.json", details)
    return result
