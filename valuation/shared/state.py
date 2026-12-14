from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from valuation.shared.io import dump_json, load_json


STATE_NAME = "run_state.json"


def load_state(run_dir: Path) -> dict[str, Any]:
    return load_json(run_dir / STATE_NAME)


def save_state(run_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    dump_json(run_dir / STATE_NAME, state)


def new_state(
    run_id: str,
    *,
    ticker: str,
    company: str,
    dcf_enabled: bool = True,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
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
