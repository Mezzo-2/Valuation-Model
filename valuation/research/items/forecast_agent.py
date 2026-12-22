"""读取已通过的简报，选择方法并生成三个完整财年的假设。"""
from __future__ import annotations

from valuation.research.items.schema import ItemSchemaError


def prepare(request: dict, brief: dict) -> dict:
    if (request.get("kind") == "corporate" and not brief.get("sufficient")
            and not brief.get("payload") and request.get("role") != "cost" and request.get("item_id") != "cost"):
        raise ItemSchemaError(["未通过校验的简报不能进入预测"])
    if request.get("role") == "cost" or request.get("item_id") == "cost":
        from valuation.forecast.corporate.operating_cost.cost_agent import run_live_cost

        card = run_live_cost(request["run_dir"])
        return {
            "item_id": request["item_id"],
            "kind": "corporate",
            "role": "cost",
            "card": card,
            "years": card.get("forecast_periods") or [],
        }
    if request["kind"] == "corporate":
        from valuation.research.segment_research.forecast_agent import run_live_forecast

        card = run_live_forecast(request["run_dir"], request["item_id"], brief.get("payload") or brief)
        return {"item_id": request["item_id"], "kind": "corporate", "card": card, "years": request.get("years") or []}
    from valuation.forecast.financial.earnings import forecast_one_line

    events = dict(request.get("events") or {})
    if brief.get("adopted"):
        adopted = set(brief.get("adopted") or [])
        events = {key: value for key, value in events.items() if key in adopted}
    events.update(brief.get("supplemental_events") or {})
    line = forecast_one_line({**request, "events": events, "questions": brief.get("questions", []), "research_brief": brief.get("payload") or brief})
    if not line.get("limit") and brief.get("limit"):
        line["limit"] = brief["limit"]
    return {
        "item_id": request["item_id"],
        "kind": "financial",
        "method": [row["method"] for row in line.get("assumptions") or []],
        "assumptions": line.get("assumptions") or [],
        "years": request.get("years") or [],
        "values": line.get("values") or [],
        "line": line,
    }
