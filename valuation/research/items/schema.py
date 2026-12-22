"""逐项简报与预测的最低校验。未通过的简报不能进入预测。"""
from __future__ import annotations


class ItemSchemaError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("\n".join(errors))


def validate_brief(brief: dict) -> None:
    errors = []
    if not brief.get("item_id"):
        errors.append("缺少 item_id")
    if "sufficient" not in brief:
        errors.append("简报未标明证据是否充分")
    if brief.get("sufficient") and not brief.get("questions"):
        errors.append("充分的简报仍需保留研究问题")
    if errors:
        raise ItemSchemaError(errors)


def validate_forecast(forecast: dict, years: list) -> None:
    errors = []
    got = forecast.get("years") or [row.get("year") for row in forecast.get("assumptions") or []]
    if list(got) != list(years):
        errors.append("预测必须覆盖三个完整财年")
    if errors:
        raise ItemSchemaError(errors)
