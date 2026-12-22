"""所有企业共用的阶段调度、方法选择和恢复循环。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from valuation.report.workbook import WorkbookArtifactError
from valuation.shared.io import dossier_path, dump_json, spec_dir
from valuation.shared.state import save_failure, save_state


def execute(args: argparse.Namespace, parser: argparse.ArgumentParser, run_dir: Path, state: dict) -> int:
    if state.get("business_type") == "financial" and args.rebuild_only:
        from valuation.financial_stages import rebuild_pb
        return rebuild_pb(run_dir, state)
    mapping_input = None
    if args.annual_parent_mapping is not None:
        from valuation.research.contracts import SchemaError
        from valuation.research.segment_split.split_plan import read_annual_parent_mapping
        if args.rebuild_only or (args.resume and "historical_fill" in state.get("completed", [])):
            parser.error("年度映射用于尚未完成历史回填的运行")
        ticker = state["ticker"] if args.resume else args.ticker
        try:
            mappings = read_annual_parent_mapping(args.annual_parent_mapping, ticker)
        except (OSError, json.JSONDecodeError, SchemaError) as exc:
            parser.error(str(exc))
        mapping_input = {"ticker": ticker, "annual_parent_mapping": mappings}

    if args.resume and (args.with_dcf or args.pe_only):
        state["dcf_enabled"] = args.with_dcf
        state["completed"] = [s for s in state.get("completed", [])
                              if s not in {"dcf", "research_dossier", "build", "certify"}]
        save_state(run_dir, state)
    if mapping_input is not None:
        dump_json(spec_dir(run_dir) / "annual_parent_mapping.json", mapping_input)

    if args.rebuild_only:
        if args.with_dcf and not (spec_dir(run_dir) / "dcf_inputs.json").exists():
            from valuation.methods.dcf.write import run_dcf
            run_dcf(run_dir)
        from valuation.corporate_stages import _build_and_certify
        return _build_and_certify(run_dir, state)

    return _advance(run_dir, state)


def _advance(run_dir: Path, state: dict) -> int:
    state.setdefault("completed", [])
    financial = state.get("business_type") == "financial"
    if financial:
        from valuation import financial_stages as plan
    else:
        from valuation import corporate_stages as plan
    plan.check_artifacts(run_dir, state)
    stages = plan.STAGES
    rebuilt_for_certify = False
    while stage := next((name for name in stages if name not in state["completed"]
                         and name not in state.get("skipped_financial_stages", [])), None):
        state["current_stage"] = stage
        state["current_segment"] = None
        state["status"] = "running"
        state.pop("failure", None)
        if stage in {"peer_valuation", "calculate", "dcf"}:
            state["selected_methods"] = ["pb"] if financial else ["pe"]
            if not financial and state.get("dcf_enabled"):
                state["selected_methods"].append("dcf")
        elif stage not in {"research_dossier", "build", "publish", "certify"}:
            state.pop("selected_methods", None)
        save_state(run_dir, state)
        print(f"\n== {stage} ==", flush=True)
        try:
            plan.run_stage(stage, run_dir, state)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:
            save_failure(run_dir, state, exc)
            if stage == "certify" and isinstance(exc, WorkbookArtifactError) and not rebuilt_for_certify:
                plan.schedule_workbook_rebuild(run_dir, state, str(exc))
                rebuilt_for_certify = True
                continue
            raise
        state["completed"] = [s for s in stages if s == stage or s in state["completed"]]
        state["current_segment"] = None
        save_state(run_dir, state)

    state["status"] = "done"
    save_state(run_dir, state)
    print("\n完成。")
    print(f"Excel: {state.get('workbook')}")
    print(f"底稿: {dossier_path(run_dir, state.get('company'))}")
    return 0
