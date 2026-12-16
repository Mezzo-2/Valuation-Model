"""独立 P/B 流程阶段编排器（新建、断点续跑与本地重建）。

阶段清单：route -> collect -> research -> forecast -> calculate -> publish -> certify。
不导入 valuation.pipeline、valuation.workbook 或任何 PE/DCF/分部模块。
"""

from __future__ import annotations

import json
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any

from valuation.pb.calculate import calculate_pb
from valuation.pb.financials import collect_and_normalize_pb_inputs
from valuation.pb.forecast import build_pb_forecast
from valuation.pb.report import write_pb_dossier, write_pb_snapshot
from valuation.pb.research import run_pb_research
from valuation.pb.routing import classify_security
from valuation.pb.schema import (
    PB_STAGES,
    validate_forecast,
    validate_inputs,
    validate_research,
    validate_results,
)
from valuation.pb.workbook import PbWorkbookError, build_pb_workbook, certify_pb_workbook
from valuation.shared.io import (
    artifacts_dir,
    dossier_path,
    dump_json,
    load_json,
    logs_dir,
)
from valuation.shared.state import save_state


def _fingerprint(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(raw).hexdigest()


class PbCertificationFailure(SystemExit):
    def __init__(self, errors: list[str]):
        super().__init__(2)
        self.errors = errors


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _inputs_fingerprint(run_dir: Path, names: tuple[str, ...]) -> str:
    versions = {}
    for name in names:
        digest = _file_sha256(run_dir / name)
        if digest is not None:
            versions[name] = digest
    return _fingerprint(versions)


def _pb_workbook_version(run_dir: Path, wb_path: Path) -> str:
    versions = {}
    for p in (
        wb_path,
        run_dir / "pb_inputs.json",
        run_dir / "pb_research.json",
        run_dir / "pb_forecast.json",
        run_dir / "pb_results.json",
    ):
        digest = _file_sha256(p)
        if digest is not None:
            versions[p.name] = digest
    return _fingerprint(versions)


def _invalidate_from(run_dir: Path, state: dict[str, Any], stage: str) -> None:
    affected = set(PB_STAGES[PB_STAGES.index(stage):])
    state["completed"] = [s for s in state.get("completed", []) if s not in affected]
    state["status"] = "running"
    state.setdefault("gates", {}).pop("certify", None)
    save_state(run_dir, state)


def _check_pb_artifacts(run_dir: Path, state: dict[str, Any]) -> None:
    """续跑前校验各已完成阶段产物与指纹，自动定位失效的最早下游阶段。"""
    completed = list(state.get("completed") or [])
    fp_map = state.setdefault("pb_fingerprints", {})

    if "route" in completed and not (run_dir / "route_evidence.json").is_file():
        _invalidate_from(run_dir, state, "route")
        return

    if "collect" in completed:
        try:
            validate_inputs(load_json(run_dir / "pb_inputs.json"))
        except Exception:
            _invalidate_from(run_dir, state, "collect")
            return

    if "research" in completed:
        try:
            validate_research(load_json(run_dir / "pb_research.json"))
        except Exception:
            _invalidate_from(run_dir, state, "research")
            return

    if "forecast" in completed:
        expected_fp = _inputs_fingerprint(run_dir, ("pb_inputs.json", "pb_research.json"))
        try:
            validate_forecast(load_json(run_dir / "pb_forecast.json"))
            if fp_map.get("forecast_inputs") and fp_map["forecast_inputs"] != expected_fp:
                _invalidate_from(run_dir, state, "forecast")
                return
        except Exception:
            _invalidate_from(run_dir, state, "forecast")
            return

    if "calculate" in completed:
        expected_fp = _inputs_fingerprint(run_dir, ("pb_inputs.json", "pb_forecast.json"))
        try:
            validate_results(load_json(run_dir / "pb_results.json"))
            if fp_map.get("calculate_inputs") and fp_map["calculate_inputs"] != expected_fp:
                _invalidate_from(run_dir, state, "calculate")
                return
        except Exception:
            _invalidate_from(run_dir, state, "calculate")
            return

    if "publish" in completed:
        wb = Path(state["workbook"]) if state.get("workbook") else None
        if wb is None or not wb.is_file() or state.get("workbook_version") != _pb_workbook_version(run_dir, wb):
            _invalidate_from(run_dir, state, "publish")
            return

    if "certify" in completed:
        cert_path = artifacts_dir(run_dir) / "certify.json"
        try:
            cert = load_json(cert_path)
            if cert.get("pass") is not True or cert.get("calc_fails") != []:
                _invalidate_from(run_dir, state, "certify")
        except Exception:
            _invalidate_from(run_dir, state, "certify")


def _save_pb_failure(run_dir: Path, state: dict[str, Any], exc: BaseException) -> None:
    stage = state.get("current_stage") or "unknown"
    failure = {
        "stage": stage,
        "type": type(exc).__name__,
        "error": str(exc),
        "recovery_stage": stage,
    }
    if isinstance(exc, PbCertificationFailure):
        failure["details"] = exc.errors
    state["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
    state["failure"] = failure
    if stage == "certify":
        state.setdefault("gates", {})["certify"] = "FAIL"
    save_state(run_dir, state)
    dump_json(logs_dir(run_dir) / "repair" / stage / "stage_failure.json", failure)


def rebuild_pb(run_dir: Path, state: dict[str, Any]) -> int:
    """仅用本地已落盘的 pb_inputs / pb_research / pb_forecast 重算结果、工作簿、底稿与验表。"""
    print("== pb rebuild-only ==", flush=True)
    inputs = load_json(run_dir / "pb_inputs.json")
    research = load_json(run_dir / "pb_research.json")
    forecast = load_json(run_dir / "pb_forecast.json")
    validate_inputs(inputs)
    validate_research(research)
    validate_forecast(forecast)

    # 若研究资料变化而预测尚未随研究刷新，阻止用旧假设匹配新证据
    fp_map = state.setdefault("pb_fingerprints", {})
    research_fp = _file_sha256(run_dir / "pb_research.json")
    if fp_map.get("research_sha256") and research_fp and fp_map["research_sha256"] != research_fp:
        raise ValueError("pb_research.json 已变更，请先重新执行 forecast 阶段后再重建")

    results = calculate_pb(inputs, forecast)
    validate_results(results)
    dump_json(run_dir / "pb_results.json", results)
    fp_map["calculate_inputs"] = _inputs_fingerprint(run_dir, ("pb_inputs.json", "pb_forecast.json"))

    wb_path = build_pb_workbook(run_dir, inputs=inputs, research=research, forecast=forecast, results=results)
    write_pb_snapshot(run_dir, inputs=inputs, results=results)
    dossier = write_pb_dossier(run_dir, inputs=inputs, research=research, forecast=forecast, results=results)
    state["workbook"] = str(wb_path)
    state["dossier"] = str(dossier)
    state["workbook_version"] = _pb_workbook_version(run_dir, wb_path)

    report = certify_pb_workbook(run_dir, wb_path)
    dump_json(artifacts_dir(run_dir) / "certify.json", report)
    calc_fails = report.get("calc_fails") or []
    state.setdefault("gates", {})["certify"] = "FAIL" if calc_fails else "PASS"
    if calc_fails:
        state["current_stage"] = "certify"
        state["completed"] = [s for s in state.get("completed", []) if s != "certify"]
        exc = PbCertificationFailure(calc_fails)
        _save_pb_failure(run_dir, state, exc)
        return exc.code

    state["completed"] = list(PB_STAGES)
    state["status"] = "done"
    state.pop("failure", None)
    save_state(run_dir, state)
    print(f"certify PASS  {wb_path}")
    return 0


def run_pb(
    run_dir: Path,
    state: dict[str, Any],
    *,
    rebuild_only: bool = False,
    mcp: Any = None,
) -> int:
    """运行或续跑独立 P/B 流程（调用方需已持有目录锁）。"""
    state["workflow"] = "pb"
    state.setdefault("completed", [])
    fp_map = state.setdefault("pb_fingerprints", {})

    if rebuild_only:
        return rebuild_pb(run_dir, state)

    _check_pb_artifacts(run_dir, state)

    while stage := next((s for s in PB_STAGES if s not in state["completed"]), None):
        state["current_stage"] = stage
        state["status"] = "running"
        state.pop("failure", None)
        save_state(run_dir, state)
        print(f"\n== {stage} ==", flush=True)
        try:
            _run_pb_stage(stage, run_dir, state, fp_map, mcp=mcp)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:
            _save_pb_failure(run_dir, state, exc)
            raise
        state["completed"] = [s for s in PB_STAGES if s in {*state["completed"], stage}]
        save_state(run_dir, state)

    state["status"] = "done"
    save_state(run_dir, state)
    print("\n完成（P/B 独立流程）。")
    print(f"Excel: {state.get('workbook')}")
    print(f"底稿: {dossier_path(run_dir, state.get('company'))}")
    return 0


def _run_pb_stage(
    stage: str,
    run_dir: Path,
    state: dict[str, Any],
    fp_map: dict[str, str],
    *,
    mcp: Any = None,
) -> None:
    if stage == "route":
        if not (run_dir / "route_evidence.json").is_file():
            evidence = classify_security(
                state["ticker"],
                state["company"],
                run_dir=run_dir,
                mcp=mcp,
                forced_method="pb",
            )
            state["industry"] = evidence["industry"]
            state["route_evidence"] = "route_evidence.json"
    elif stage == "collect":
        evidence = load_json(run_dir / "route_evidence.json")
        inputs = collect_and_normalize_pb_inputs(
            ticker=state["ticker"],
            company=state["company"],
            route_evidence=evidence,
            run_dir=run_dir,
            mcp=mcp,
        )
        validate_inputs(inputs)
    elif stage == "research":
        inputs = load_json(run_dir / "pb_inputs.json")
        research = run_pb_research(pb_inputs=inputs, run_dir=run_dir, mcp=mcp)
        validate_research(research)
        sha = _file_sha256(run_dir / "pb_research.json")
        if sha:
            fp_map["research_sha256"] = sha
    elif stage == "forecast":
        inputs = load_json(run_dir / "pb_inputs.json")
        research = load_json(run_dir / "pb_research.json")
        forecast = build_pb_forecast(pb_inputs=inputs, pb_research=research, run_dir=run_dir)
        validate_forecast(forecast)
        fp_map["forecast_inputs"] = _inputs_fingerprint(run_dir, ("pb_inputs.json", "pb_research.json"))
        sha = _file_sha256(run_dir / "pb_research.json")
        if sha:
            fp_map["research_sha256"] = sha
    elif stage == "calculate":
        inputs = load_json(run_dir / "pb_inputs.json")
        forecast = load_json(run_dir / "pb_forecast.json")
        results = calculate_pb(inputs, forecast)
        validate_results(results)
        dump_json(run_dir / "pb_results.json", results)
        fp_map["calculate_inputs"] = _inputs_fingerprint(run_dir, ("pb_inputs.json", "pb_forecast.json"))
    elif stage == "publish":
        inputs = load_json(run_dir / "pb_inputs.json")
        research = load_json(run_dir / "pb_research.json")
        forecast = load_json(run_dir / "pb_forecast.json")
        results = load_json(run_dir / "pb_results.json")
        wb_path = build_pb_workbook(
            run_dir, inputs=inputs, research=research, forecast=forecast, results=results
        )
        write_pb_snapshot(run_dir, inputs=inputs, results=results)
        dossier = write_pb_dossier(
            run_dir, inputs=inputs, research=research, forecast=forecast, results=results
        )
        state["workbook"] = str(wb_path)
        state["dossier"] = str(dossier)
        state["workbook_version"] = _pb_workbook_version(run_dir, wb_path)
        print(f"workbook: {wb_path}")
    elif stage == "certify":
        wb_path = Path(state["workbook"]) if state.get("workbook") else None
        if wb_path is None or not wb_path.is_file():
            raise PbWorkbookError("P/B 工作簿缺失")
        report = certify_pb_workbook(run_dir, wb_path)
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
            raise PbCertificationFailure(calc_fails)
        print(f"certify PASS  {wb_path}")
