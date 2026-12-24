from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from typing import Any

from valuation.shared.io import (
    BATCH_OUTPUT_DIR,
    OUTPUT_DIR,
    dump_json,
    exclusive_file_lock,
    find_run_in_output,
    logs_dir,
    runtime_dir,
)
from valuation.shared.state import load_state, new_state, save_state


def _find_run(token: str) -> Path:
    as_path = Path(token)
    if (as_path / "run_state.json").exists():
        return as_path.resolve()
    return find_run_in_output(token, OUTPUT_DIR, BATCH_OUTPUT_DIR)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="估值模型：支持经营研究、预测与估值")
    parser.add_argument("--ticker", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--market", choices=("A", "HK", "US"), default="", help="可选。只校验与证券代码后缀是否一致")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--resume", default="", help="续跑已有运行 ID 或绝对路径")
    location.add_argument("--run-dir", type=Path, help="为新任务指定尚不存在的输出目录")
    parser.add_argument(
        "--method",
        choices=("auto", "pe", "pb"),
        default="auto",
        help="估值流程：auto（由路由 Agent 选择流程）、pe（普通企业 P/E）、pb（金融 P/B）",
    )
    parser.add_argument("--annual-parent-mapping", type=Path, help="读入有披露依据的年度分部映射 JSON（仅 PE 流程）")
    parser.add_argument("--rebuild-only", action="store_true")
    methods = parser.add_mutually_exclusive_group()
    methods.add_argument("--with-dcf", action="store_true", help="为已有任务启用 DCF 并重跑后续阶段（仅 PE 流程）")
    methods.add_argument("--pe-only", action="store_true", help="仅保留原PE模型（仅 PE 流程）")
    return parser


def _assert_no_pe_only_options(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    conflicts: list[str] = []
    if args.with_dcf:
        conflicts.append("--with-dcf")
    if args.pe_only:
        conflicts.append("--pe-only")
    if args.annual_parent_mapping is not None:
        conflicts.append("--annual-parent-mapping")
    if conflicts:
        parser.error(f"P/B 估值流程不支持既有 PE 专属参数: {', '.join(conflicts)}")


def _allocate_run_dir(ticker: str, requested_dir: Path | None) -> tuple[Path, str]:
    if requested_dir is None:
        run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + ticker
        run_dir = OUTPUT_DIR / run_id
    else:
        run_dir = requested_dir.resolve()
        run_id = run_dir.name
    try:
        run_dir.mkdir(parents=True)
    except FileExistsError:
        if requested_dir is not None:
            raise
        run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + ticker
        run_dir = OUTPUT_DIR / run_id
        run_dir.mkdir(parents=True)
    return run_dir, run_id


def _record_route_failure(run_dir: Path, state: dict[str, Any], exc: BaseException) -> None:
    failure = {
        "stage": "route",
        "type": type(exc).__name__,
        "error": str(exc),
        "recovery_stage": "route",
    }
    state["current_stage"] = "route"
    state["status"] = "failed"
    state["route"] = None
    state["failure"] = failure
    save_state(run_dir, state)
    dump_json(logs_dir(run_dir) / "repair" / "route" / "stage_failure.json", failure)


def main(argv: list[str] | None = None) -> int:
    from valuation.routing import RoutingError, classify_security

    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.resume:
        run_dir = _find_run(args.resume)
        try:
            load_state(run_dir)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        if not (args.ticker and args.name):
            parser.error("需要同时提供 --ticker 与 --name")
        if args.method == "pb":
            _assert_no_pe_only_options(args, parser)
        run_dir, run_id = _allocate_run_dir(args.ticker, args.run_dir)
        print(f"run_id={run_id}")
        print(f"run_dir={run_dir}")

    with exclusive_file_lock(runtime_dir(run_dir) / "run.lock"):
        if args.resume:
            state = load_state(run_dir)
        else:
            state = new_state(run_id, ticker=args.ticker, company=args.name,
                              dcf_enabled=not args.pe_only)
            state["requested_method"] = args.method
        if state["route"] is None:
            method = state.get("requested_method", args.method) if args.method == "auto" else args.method
            state["requested_method"] = method
            state["current_stage"] = "route"
            save_state(run_dir, state)
            try:
                evidence = classify_security(
                    state["ticker"], state["company"], run_dir=run_dir,
                    forced_method=None if method == "auto" else method,
                    declared_market=args.market or None,
                )
            except RoutingError as exc:
                _record_route_failure(run_dir, state, exc)
                print(f"route FAIL: {exc}")
                return 1
            state.update(route=evidence["route"], route_reason=evidence["reason"],
                         route_evidence="route_evidence.json")
            state.pop("failure", None)
            state["market"] = evidence.get("market_type")
        financial = state["route"] == "finance"
        if args.resume and args.method != "auto" and args.method != ("pb" if financial else "pe"):
            parser.error("续跑不能切换已有财务口径，请新建任务")
        if financial:
            state["dcf_enabled"] = False
        save_state(run_dir, state)
        if financial:
            _assert_no_pe_only_options(args, parser)
        from valuation.workflow import execute
        return execute(args, parser, run_dir, state)


if __name__ == "__main__":
    raise SystemExit(main())
