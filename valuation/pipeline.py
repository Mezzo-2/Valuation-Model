from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import deque
from datetime import datetime
from hashlib import file_digest
from pathlib import Path
from zipfile import is_zipfile

from valuation.segment_split.schema import SchemaError
from valuation.segment_split.split_plan import read_annual_parent_mapping
from valuation.shared.io import (
    BATCH_OUTPUT_DIR, OUTPUT_DIR, active_segment_artifacts, artifacts_dir, dossier_path, dump_json,
    exclusive_file_lock, load_json, logs_dir, safe_segment_filename, spec_dir,
)
from valuation.shared.repair import fingerprint
from valuation.shared.state import load_state, new_state, save_state
from valuation.workbook.build import build_workbook
from valuation.workbook.certify import WorkbookArtifactError, certify_workbook

ROOT = Path(__file__).resolve().parents[1]

STAGES = [
    "historical_financials",
    "segment_split",
    "historical_fill",
    "segment_research",
    "operating_cost",
    "peer_valuation",
    "dcf",
    "research_dossier",
    "build",
    "certify",
]

STAGE_MODULES = {
    "historical_financials": "valuation.historical_financials.write",
    "segment_split": "valuation.segment_split.write",
    "historical_fill": "valuation.segment_split.write_hist",
    "segment_research": "valuation.segment_research.write",
    "operating_cost": "valuation.operating_cost.write",
    "peer_valuation": "valuation.peer_valuation.write",
    "dcf": "valuation.dcf.write",
    "research_dossier": "valuation.research_dossier.write",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="估值模型：各阶段写 JSON，再一次编译 Excel")
    parser.add_argument("--ticker", default="")
    parser.add_argument("--name", default="")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--resume", default="", help="续跑已有运行 ID 或绝对路径")
    location.add_argument("--run-dir", type=Path, help="为新任务指定尚不存在的输出目录")
    parser.add_argument("--annual-parent-mapping", type=Path, help="读入有披露依据的年度分部映射 JSON")
    parser.add_argument("--rebuild-only", action="store_true")
    methods = parser.add_mutually_exclusive_group()
    methods.add_argument("--with-dcf", action="store_true", help="为旧任务启用DCF并重跑后续阶段")
    methods.add_argument("--pe-only", action="store_true", help="仅保留原PE模型")
    args = parser.parse_args(argv)

    if args.resume:
        run_dir = _find_run(args.resume)
        with exclusive_file_lock(logs_dir(run_dir) / ".pipeline.lock"):
            return _start(args, parser, run_dir, load_state(run_dir))
    if not (args.ticker and args.name):
        parser.error("需要同时提供 --ticker 与 --name")
    return _start(args, parser)


def _start(args: argparse.Namespace, parser: argparse.ArgumentParser,
           run_dir: Path | None = None, state: dict | None = None) -> int:
    mapping_input = None
    if args.annual_parent_mapping is not None:
        if args.rebuild_only or (args.resume and "historical_fill" in state.get("completed", [])):
            parser.error("年度映射用于尚未完成历史回填的运行")
        ticker = state["ticker"] if args.resume else args.ticker
        try:
            mappings = read_annual_parent_mapping(args.annual_parent_mapping, ticker)
        except (OSError, json.JSONDecodeError, SchemaError) as exc:
            parser.error(str(exc))
        mapping_input = {"ticker": ticker, "annual_parent_mapping": mappings}

    if args.resume:
        if args.with_dcf or args.pe_only:
            state["dcf_enabled"] = args.with_dcf
            state["completed"] = [s for s in state.get("completed", []) if s not in {"dcf", "research_dossier", "build", "certify"}]
            save_state(run_dir, state)
    else:
        ticker = args.ticker
        company = args.name
        if args.run_dir is None:
            run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + ticker
            run_dir = OUTPUT_DIR / run_id
        else:
            run_dir = args.run_dir.resolve()
            run_id = run_dir.name
        try:
            run_dir.mkdir(parents=True)
        except FileExistsError:
            if args.run_dir is not None:
                raise
            run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + ticker
            run_dir = OUTPUT_DIR / run_id
            run_dir.mkdir(parents=True)
        with exclusive_file_lock(logs_dir(run_dir) / ".pipeline.lock"):
            state = new_state(run_id, ticker=ticker, company=company, dcf_enabled=not args.pe_only)
            save_state(run_dir, state)
            print(f"run_id={run_id}")
            print(f"run_dir={run_dir}")
            return _execute(args, run_dir, state, mapping_input)
    return _execute(args, run_dir, state, mapping_input)


def _execute(args: argparse.Namespace, run_dir: Path, state: dict, mapping_input: dict | None) -> int:
    if mapping_input is not None:
        dump_json(spec_dir(run_dir) / "annual_parent_mapping.json", mapping_input)

    if args.rebuild_only:
        if args.with_dcf and not (spec_dir(run_dir) / "dcf_inputs.json").exists():
            from valuation.dcf.write import run_dcf
            run_dcf(run_dir)
        return _build_and_certify(run_dir, state)

    return _advance(run_dir, state)


def _find_run(token: str) -> Path:
    direct = OUTPUT_DIR / token
    if (direct / "run_state.json").exists():
        return direct
    matches = sorted(
        path.parent
        for path in OUTPUT_DIR.rglob("run_state.json")
        if token == path.parent.name or (token in path.parent.name and not path.is_relative_to(BATCH_OUTPUT_DIR))
    )
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"找不到建模目录: {token}")
    names = ", ".join(path.name for path in matches)
    raise SystemExit(f"建模目录不唯一: {token} -> {names}")


def _advance(run_dir: Path, state: dict) -> int:
    state.setdefault("completed", [])
    _check_completed_artifacts(run_dir, state)
    rebuilt_for_certify = False
    while stage := next((name for name in STAGES if name not in state["completed"]), None):
        state["current_stage"] = stage
        state["current_segment"] = None
        state["status"] = "running"
        state.pop("failure", None)
        save_state(run_dir, state)
        print(f"\n== {stage} ==", flush=True)
        try:
            _run_stage(stage, run_dir, state)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:
            _save_failure(run_dir, state, exc)
            if stage == "certify" and isinstance(exc, WorkbookArtifactError) and not rebuilt_for_certify:
                _schedule_workbook_rebuild(run_dir, state, str(exc))
                rebuilt_for_certify = True
                continue
            raise
        state["completed"] = sorted({*state["completed"], stage})
        state["current_segment"] = None
        save_state(run_dir, state)

    state["status"] = "done"
    save_state(run_dir, state)
    print("\n完成。")
    print(f"Excel: {state.get('workbook')}")
    print(f"底稿: {dossier_path(run_dir, state.get('company'))}")
    return 0


def _run_stage(stage: str, run_dir: Path, state: dict) -> None:
    if stage in {"research_dossier", "build"}:
        from valuation.historical_financials.fx import ensure_valuation_fx
        ensure_valuation_fx(run_dir)
    if stage == "segment_research":
        from valuation.segment_research.gather import gather_forecasts

        for name in _forecasts_to_run(run_dir):
            state["current_segment"] = name
            save_state(run_dir, state)
            _spawn(stage, run_dir, extra=["--segment", name, "--reuse-search"])
        state["current_segment"] = None
        save_state(run_dir, state)
        gather_forecasts(run_dir)
    elif stage == "build":
        path = build_workbook(run_dir)
        state["workbook"] = str(path)
        state["workbook_version"] = _workbook_version(run_dir, path)
        print(f"workbook: {path}")
    elif stage == "certify":
        path = Path(state["workbook"]) if state.get("workbook") else None
        if path is None or _workbook_is_stale(run_dir, state):
            raise WorkbookArtifactError("工作簿缺失、已改变或使用了旧版输入")
        _certify(run_dir, state, path)
        if not state.get("workbook_version"):
            state["workbook_version"] = _workbook_version(run_dir, path)
    elif stage == "dcf":
        if state.get("dcf_enabled", False):
            _spawn(stage, run_dir, extra=["--refresh"] if state.get("refresh_dcf") else None)
            state.pop("refresh_dcf", None)
    else:
        _spawn(stage, run_dir)


def _forecasts_to_run(run_dir: Path) -> list[str]:
    from valuation.segment_research.brief_agent import load_cached_brief
    from valuation.segment_research.forecast_agent import reuse_forecast

    root = spec_dir(run_dir)
    facts = load_json(root / "facts.json")
    notes = load_json(root / "segment_split_notes.json")
    missing = []
    for row in notes["final_segments"]:
        segment = row["name"]
        brief = load_cached_brief(run_dir, segment, facts, row, notes)
        if brief is None or not reuse_forecast(run_dir, segment, facts, row, brief):
            missing.append(segment)
    return missing


def _check_completed_artifacts(run_dir: Path, state: dict) -> None:
    from valuation.operating_cost.schema import require_cost

    root = spec_dir(run_dir)
    completed = state.setdefault("completed", [])
    if "segment_research" in completed and _forecasts_to_run(run_dir):
        _invalidate_from(run_dir, state, "segment_research")
    if "operating_cost" in state["completed"]:
        try:
            require_cost(load_json(root / "cost_assumptions.json"), load_json(root / "facts.json"))
        except (FileNotFoundError, ValueError, TypeError, AttributeError, SchemaError):
            _invalidate_from(run_dir, state, "operating_cost")
    if "certify" in state["completed"]:
        if _workbook_is_stale(run_dir, state):
            _schedule_workbook_rebuild(run_dir, state, "已验表工作簿缺失、已改变或使用了旧版输入")
        elif not state.get("workbook_version") or not _has_passed_report(run_dir):
            _invalidate_from(run_dir, state, "certify")


def _has_passed_report(run_dir: Path) -> bool:
    try:
        report = load_json(artifacts_dir(run_dir) / "certify.json")
    except (FileNotFoundError, ValueError):
        return False
    return isinstance(report, dict) and report.get("pass") is True and report.get("calc_fails") == []


def _invalidate_from(run_dir: Path, state: dict, stage: str) -> None:
    affected = set(STAGES[STAGES.index(stage):])
    state["completed"] = [name for name in state["completed"] if name not in affected]
    state["status"] = "running"
    state.setdefault("gates", {}).pop("certify", None)
    if "dcf" in affected and (spec_dir(run_dir) / "dcf_inputs.json").exists():
        state["refresh_dcf"] = True
    save_state(run_dir, state)


def _workbook_version(run_dir: Path, path: Path) -> str:
    root = spec_dir(run_dir)
    inputs = [root / name for name in (
        "facts.json", "company_info.json", "segment_split_notes.json", "consensus_estimates.json",
        "cost_assumptions.json", "comps_spec.json", "summary_notes.json", "dcf_inputs.json",
    )] + active_segment_artifacts(root, "forecast_notes")
    versions = {}
    for source in [path, *inputs]:
        if source.is_file():
            with source.open("rb") as stream:
                versions[source.name] = file_digest(stream, "sha256").hexdigest()
    return fingerprint(versions)


def _workbook_is_stale(run_dir: Path, state: dict) -> bool:
    if not state.get("workbook"):
        return True
    path = Path(state["workbook"])
    version = state.get("workbook_version")
    if not path.is_file():
        return True
    return version != _workbook_version(run_dir, path) if version else not is_zipfile(path)


def _schedule_workbook_rebuild(run_dir: Path, state: dict, reason: str) -> None:
    dump_json(logs_dir(run_dir) / "repair" / "certify" / "rebuild.json", {
        "workbook": state.get("workbook"), "workbook_version": state.get("workbook_version"),
        "reason": reason, "recovery_stage": "build",
    })
    _invalidate_from(run_dir, state, "build")
    print(f"certify: {reason}，从 build 重建", flush=True)


def _save_failure(run_dir: Path, state: dict, exc: BaseException) -> None:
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


def _certify(run_dir: Path, state: dict, path: Path) -> None:
    report = certify_workbook(run_dir, path)
    dump_json(artifacts_dir(run_dir) / "certify.json", report)
    if report.get("format_fails"):
        print("certify format:")
        for item in report["format_fails"]:
            print("  -", item)
    calc_fails = report.get("calc_fails") or []
    state.setdefault("gates", {})["certify"] = "FAIL" if calc_fails else "PASS"
    if calc_fails:
        print("certify FAIL:")
        for item in calc_fails:
            print("  -", item)
        raise CertificationFailure(calc_fails)
    print(f"certify PASS  {path}")


def _build_and_certify(run_dir: Path, state: dict) -> int:
    print("== rebuild-only ==")
    from valuation.historical_financials.fx import ensure_valuation_fx
    ensure_valuation_fx(run_dir)
    path = build_workbook(run_dir)
    state["workbook"] = str(path)
    state["workbook_version"] = _workbook_version(run_dir, path)
    try:
        _certify(run_dir, state, path)
    except CertificationFailure as exc:
        state["current_stage"] = "certify"
        state["completed"] = [stage for stage in state.get("completed", []) if stage != "certify"]
        _save_failure(run_dir, state, exc)
        return exc.code
    save_state(run_dir, state)
    return 0


def _spawn(stage: str, run_dir: Path, extra: list[str] | None = None) -> None:
    cmd = [sys.executable, "-m", STAGE_MODULES[stage], "--run-dir", str(run_dir)]
    if extra:
        cmd.extend(extra)
    details = deque(maxlen=12)
    with subprocess.Popen(cmd, cwd=str(ROOT), stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        for line in proc.stderr:
            print(line, end="", file=sys.stderr, flush=True)
            if line.strip():
                details.append(line.strip()[-2000:])
    if proc.returncode != 0:
        raise StageProcessError(stage, proc.returncode, list(details))


if __name__ == "__main__":
    raise SystemExit(main())
