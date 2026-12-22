from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from valuation.shared.io import dump_json, load_json, logs_dir, safe_segment_filename


STATE_NAME = "run_state.json"
ITEM_STORE_VERSION = 3


def load_state(run_dir: Path) -> dict[str, Any]:
    state = load_json(run_dir / STATE_NAME)
    if state.get("item_store_version") != ITEM_STORE_VERSION:
        raise ValueError("该目录使用旧版运行格式，不支持续跑或重建，请新建任务")
    return state


def save_state(run_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    dump_json(run_dir / STATE_NAME, state)


def new_state(
    run_id: str,
    *,
    ticker: str,
    company: str,
    dcf_enabled: bool = True,
    business_type: str | None = None,
    industry: dict[str, Any] | None = None,
    route_evidence: str | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "run_id": run_id,
        "item_store_version": ITEM_STORE_VERSION,
        "ticker": ticker,
        "company": company,
        "dcf_enabled": dcf_enabled,
        "current_stage": "init",
        "status": "running",
        "completed": [],
        "gates": {},
        "workbook": None,
        "dossier": None,
    }
    if business_type is not None:
        state["business_type"] = business_type
    if industry is not None:
        state["industry"] = industry
    if route_evidence is not None:
        state["route_evidence"] = route_evidence
    return state


def save_failure(run_dir: Path, state: dict, exc: BaseException) -> None:
    stage = state["current_stage"]
    segment = state.get("current_segment")
    failure = {"stage": stage, "segment": segment, "type": type(exc).__name__,
               "error": str(exc), "recovery_stage": stage}
    if isinstance(exc, StageProcessError):
        failure["details"] = exc.details
    if isinstance(exc, CertificationFailure):
        failure["details"] = exc.errors
    state["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
    state["failure"] = failure
    if stage == "certify":
        state.setdefault("gates", {})["certify"] = "FAIL"
    save_state(run_dir, state)
    root = logs_dir(run_dir) / "repair" / stage
    if segment:
        root /= safe_segment_filename(segment)
    dump_json(root / "stage_failure.json", failure)


class CertificationFailure(SystemExit):
    def __init__(self, errors: list[str]):
        super().__init__(2)
        self.errors = errors


class StageProcessError(SystemExit):
    def __init__(self, stage: str, returncode: int, details: list[str]):
        super().__init__(f"{stage} failed with {returncode}")
        self.returncode = returncode
        self.details = details
