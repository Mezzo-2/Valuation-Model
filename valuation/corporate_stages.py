from __future__ import annotations

import subprocess
import sys
from collections import deque
from hashlib import file_digest
from pathlib import Path
from zipfile import is_zipfile

from valuation.shared.io import (
    PROJECT_ROOT, active_segment_artifacts, artifacts_dir, dossier_path, dump_json,
    item_dir, load_json, logs_dir, relative_run_path, resolve_run_path, spec_dir,
)
from valuation.research.repair import fingerprint
from valuation.shared.state import CertificationFailure, StageProcessError, save_failure, save_state
from valuation.report.workbook.build import build_workbook
from valuation.report.workbook import WorkbookArtifactError
from valuation.report.workbook.certify import certify_workbook

ROOT = PROJECT_ROOT

from valuation.shared.stages import STAGES

STAGE_MODULES = {
    "historical_financials": "valuation.financial_data.write",
    "segment_split": "valuation.research.split.write",
    "historical_fill": "valuation.research.split.write_hist",
    "segment_research": "valuation.research.segment_research.write",
    "operating_cost": "valuation.forecast.corporate.operating_cost.write",
    "peer_valuation": "valuation.methods.pe.peer_valuation.write",
    "dcf": "valuation.methods.dcf.write",
    "research_dossier": "valuation.report.research_dossier.write",
}


def run_stage(stage: str, run_dir: Path, state: dict) -> None:
    if stage == "historical_financials":
        _spawn(stage, run_dir)
        _check_financial_inputs(run_dir, state)
        return
    if state.get("financial_limitations"):
        if stage == "research_dossier":
            _write_partial_dossier(run_dir, state)
            return
        if stage == "build":
            _build_partial(run_dir, state)
            return
    if stage in {"research_dossier", "build"}:
        from valuation.financial_data.fx import ensure_valuation_fx
        ensure_valuation_fx(run_dir)
    if stage == "segment_research":
        from valuation.research.segment_research.gather import gather_forecasts

        for name in _forecasts_to_run(run_dir):
            state["current_segment"] = name
            save_state(run_dir, state)
            _spawn(stage, run_dir, extra=["--segment", name, "--reuse-search"])
        state["current_segment"] = None
        save_state(run_dir, state)
        gather_forecasts(run_dir)
    elif stage == "build":
        path = build_workbook(run_dir)
        state["workbook"] = relative_run_path(run_dir, path)
        state["workbook_version"] = _workbook_version(run_dir, path)
        print(f"workbook: {path}")
    elif stage == "certify":
        path = resolve_run_path(run_dir, state["workbook"]) if state.get("workbook") else None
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
    from valuation.research.segment_research.brief_agent import load_cached_brief
    from valuation.research.segment_research.forecast_agent import reuse_forecast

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


def _check_financial_inputs(run_dir: Path, state: dict) -> None:
    from valuation.shared.markets import is_foreign, number

    facts = load_json(run_dir / "facts.json")
    if not facts.get("financial_data_version"):
        return
    versions = {
        "segment_split": fingerprint([facts["hist_periods"], facts["forecast_periods"],
                                      facts["income"].get("营业收入")]),
        "operating_cost": fingerprint([facts["income"], facts.get("other_op_income")]),
        "peer_valuation": fingerprint([facts["market"].get(k) for k in (
            "当前总股本_百万股", "当前股价", "每交易单位普通股数"
        )]),
        "dcf": fingerprint([facts.get("cashflow"), facts.get("balance")]),
    }
    old_versions = state.get("financial_versions")
    if old_versions:
        stage = next((name for name, version in versions.items() if old_versions.get(name) != version), None)
        if stage:
            _invalidate_from(run_dir, state, stage)
    state["financial_versions"] = versions
    previous = state.get("financial_limitations")
    periods = facts["hist_periods"]
    revenue = facts["income"].get("营业收入") or []
    market = facts["market"]
    limitations = []
    skip = []
    if facts.get("foreign_financial_sector"):
        limitations.append("发行人属于金融企业，应进入金融年度研究；普通企业分部流程不适用")
        skip = STAGES[1:7]
    elif len(revenue) != len(periods) or any(not number(value) for value in revenue):
        limitations.append("缺少可用于分部历史回填的年度营业收入")
        skip = STAGES[1:7]
    else:
        for key in ("当前股价", "当前总股本_百万股"):
            if not number(market.get(key)) or market[key] <= 0:
                limitations.append(f"缺少有效{key}")
        if is_foreign(facts) and not market.get("每交易单位普通股数"):
            limitations.append("缺少已核实的每交易单位普通股数")
        if limitations:
            skip = ["peer_valuation", "dcf"]
    if limitations != (previous or []):
        state["completed"] = [name for name in state.get("completed", []) if name not in {
            *skip, "peer_valuation", "dcf", "research_dossier", "build", "certify"
        }]
        state.setdefault("gates", {}).pop("certify", None)
    state["financial_limitations"] = limitations
    state["skipped_financial_stages"] = skip


def _write_partial_dossier(run_dir: Path, state: dict) -> None:
    facts = load_json(run_dir / "facts.json")
    lines = [f"# {facts['company']} 财务数据与估值缺口", ""]
    lines.extend(f"- {item}" for item in state["financial_limitations"])
    lines.extend(["", "已完成阶段", "", *[f"- {stage}" for stage in state["completed"]]])
    cards = active_segment_artifacts(run_dir, "forecast_notes")
    if cards:
        from os.path import relpath
        lines.extend(["", "已有分部预测", "", *[f"- [{path.parent.name}]({relpath(path, artifacts_dir(run_dir))})" for path in cards]])
    dossier_path(run_dir).parent.mkdir(parents=True, exist_ok=True)
    dossier_path(run_dir).write_text("\n".join(lines) + "\n", encoding="utf-8")
    dump_json(artifacts_dir(run_dir) / "snapshot.json", {"ticker": facts["ticker"], "method": "pe",
              "valuation_status": "insufficient_data", "valuation": {}, "missing_items": state["financial_limitations"]})


def _build_partial(run_dir: Path, state: dict) -> None:
    from valuation.report.workbook.build import build_hist_workbook
    path = build_hist_workbook(run_dir)
    state["workbook"] = relative_run_path(run_dir, path)
    state["workbook_version"] = _workbook_version(run_dir, path)


def check_artifacts(run_dir: Path, state: dict) -> None:
    from valuation.forecast.corporate.operating_cost.schema import require_cost

    root = spec_dir(run_dir)
    completed = state.setdefault("completed", [])
    if "historical_financials" in completed:
        if not (root / "facts.json").is_file():
            _invalidate_from(run_dir, state, "historical_financials")
        else:
            _check_financial_inputs(run_dir, state)
    if "segment_research" in state["completed"] and _forecasts_to_run(run_dir):
        _invalidate_from(run_dir, state, "segment_research")
    if "operating_cost" in state["completed"]:
        try:
            require_cost(load_json(item_dir(root, "cost") / "forecast.json"), load_json(root / "facts.json"))
        except (FileNotFoundError, ValueError, TypeError, AttributeError):
            _invalidate_from(run_dir, state, "operating_cost")
    if "certify" in state["completed"]:
        if _workbook_is_stale(run_dir, state):
            schedule_workbook_rebuild(run_dir, state, "已验表工作簿缺失、已改变或使用了旧版输入")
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
        "comps_spec.json", "summary_notes.json", "dcf_inputs.json",
    )] + [item_dir(root, "cost") / "forecast.json"] + active_segment_artifacts(root, "forecast_notes")
    versions = {}
    for source in [path, *inputs]:
        if source.is_file():
            with source.open("rb") as stream:
                resolved = source.resolve()
                base = root.resolve()
                versions[str(resolved.relative_to(base)) if resolved.is_relative_to(base) else str(resolved)] = file_digest(stream, "sha256").hexdigest()
    return fingerprint(versions)


def _workbook_is_stale(run_dir: Path, state: dict) -> bool:
    if not state.get("workbook"):
        return True
    path = resolve_run_path(run_dir, state["workbook"])
    version = state.get("workbook_version")
    if not path.is_file():
        return True
    return version != _workbook_version(run_dir, path) if version else not is_zipfile(path)


def schedule_workbook_rebuild(run_dir: Path, state: dict, reason: str) -> None:
    dump_json(logs_dir(run_dir) / "repair" / "certify" / "rebuild.json", {
        "workbook": state.get("workbook"), "workbook_version": state.get("workbook_version"),
        "reason": reason, "recovery_stage": "build",
    })
    _invalidate_from(run_dir, state, "build")
    print(f"certify: {reason}，从 build 重建", flush=True)


def _certify(run_dir: Path, state: dict, path: Path) -> None:
    if state.get("financial_limitations"):
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException
        from zipfile import BadZipFile

        try:
            wb = load_workbook(path, read_only=True)
        except (OSError, ValueError, InvalidFileException, BadZipFile) as exc:
            raise WorkbookArtifactError(f"历史财务数据表无法读取：{exc}") from exc
        try:
            fails = []
            if wb.sheetnames != ["历史财务数据"]:
                fails.append("缺少历史财务数据表")
            else:
                facts = load_json(run_dir / "facts.json")
                rows = list(wb["历史财务数据"].values)
                series = next((row[1:] for row in rows if row[0] == "营业收入"), [])
                expected = ["-" if x is None else x for x in facts["income"].get("营业收入", [])]
                if list(series[:len(expected)]) != expected:
                    fails.append("历史财务数据表的营业收入与最终财务快照不一致")
            report = {"pass": not fails, "calc_fails": fails, "data_warnings": state["financial_limitations"]}
        finally:
            wb.close()
    else:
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
    if state.get("financial_limitations"):
        _build_partial(run_dir, state)
        _certify(run_dir, state, resolve_run_path(run_dir, state["workbook"]))
        save_state(run_dir, state)
        return 0
    from valuation.financial_data.fx import ensure_valuation_fx
    ensure_valuation_fx(run_dir)
    path = build_workbook(run_dir)
    state["workbook"] = relative_run_path(run_dir, path)
    state["workbook_version"] = _workbook_version(run_dir, path)
    try:
        _certify(run_dir, state, path)
    except CertificationFailure as exc:
        state["current_stage"] = "certify"
        state["completed"] = [stage for stage in state.get("completed", []) if stage != "certify"]
        save_failure(run_dir, state, exc)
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
