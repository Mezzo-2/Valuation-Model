from __future__ import annotations

import json
from contextlib import contextmanager
from fcntl import LOCK_EX, flock
from pathlib import Path
from typing import Any
from uuid import uuid4
from hashlib import sha256

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUTPUT_DIR = PROJECT_ROOT / "output" / "runs"
BATCH_OUTPUT_DIR = PROJECT_ROOT / "output" / "batches"
SMOKE_OUTPUT_DIR = PROJECT_ROOT / "output" / "smoke"
SEGMENT_FILES = {"research_brief": "brief.json", "forecast_notes": "forecast.json"}


def find_run_in_output(token: str, output_dir: Path, batch_output_dir: Path) -> Path:
    direct = output_dir / token
    if (direct / "run_state.json").exists():
        return direct
    matches = set(
        path.parent
        for path in output_dir.rglob("run_state.json")
        if token == path.parent.name
        or (token in path.parent.name and not path.is_relative_to(batch_output_dir))
    )
    matches.update(path.parent for path in batch_output_dir.rglob("run_state.json") if token == path.parent.name)
    matches = sorted(matches)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"找不到建模目录: {token}")
    names = ", ".join(path.name for path in matches)
    raise SystemExit(f"建模目录不唯一: {token} -> {names}")


def dump_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def exclusive_file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as lock:
        flock(lock, LOCK_EX)
        yield


def spec_dir(run_dir: Path) -> Path:
    return run_dir


def artifacts_dir(run_dir: Path) -> Path:
    return run_dir / "deliverables"


def logs_dir(run_dir: Path) -> Path:
    return run_dir / "logs"


def runtime_dir(run_dir: Path) -> Path:
    return run_dir / "work" / "runtime"


def evidence_dir(run_dir: Path) -> Path:
    return run_dir / "evidence"


def workbook_filename(company: str | None, ticker: str | None = None) -> str:
    name = _safe_filename(company) or _safe_filename(ticker) or "未命名"
    return f"{name}_估值模型.xlsx"


def workbook_path(run_dir: Path, company: str | None = None, ticker: str | None = None) -> Path:
    return artifacts_dir(run_dir) / workbook_filename(company, ticker)


def relative_run_path(run_dir: Path, path: Path) -> str:
    return str(path.resolve().relative_to(run_dir.resolve()))


def resolve_run_path(run_dir: Path, value: str) -> Path:
    path = (run_dir / value).resolve()
    if not path.is_relative_to(run_dir.resolve()):
        raise ValueError("产物路径超出当前运行目录")
    return path


def _safe_filename(text: str | None) -> str:
    cleaned = "".join(ch for ch in str(text or "").strip() if ch not in '\\/:*?"<>|')
    return cleaned.strip(" .")


def safe_segment_filename(segment: str) -> str:
    text = str(segment or "").strip().replace("/", "／").replace("\\", "＼")
    return _safe_filename(text) or "未命名分部"


def segment_artifact(root: Path, prefix: str, segment: str) -> Path:
    return item_dir(root, segment) / SEGMENT_FILES[prefix]


def active_segment_artifacts(root: Path, prefix: str) -> list[Path]:
    notes_path = root / "segment_split_notes.json"
    if not notes_path.is_file():
        return sorted((root / "work" / "items").glob(f"*/{SEGMENT_FILES[prefix]}"))
    return [segment_artifact(root, prefix, row["name"])
            for row in load_json(notes_path).get("final_segments", []) if row.get("name")]


def item_dir(run_dir: Path, item_id: str) -> Path:
    """为对象生成可读且不受路径字符影响的独立目录。"""
    digest = sha256(str(item_id).encode("utf-8")).hexdigest()
    label = safe_segment_filename(str(item_id))[:40] or "未命名"
    return run_dir / "work" / "items" / f"{label}__{digest[:16]}"


def dossier_path(run_dir: Path, company: str | None = None) -> Path:
    return artifacts_dir(run_dir) / "research_dossier.md"
