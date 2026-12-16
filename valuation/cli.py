"""统一估值 CLI 入口：证券识别、流程分派与断点续跑。

选路后再按需导入对应执行器：
- P/B 路径仅导入 valuation.pb.*，不加载 valuation.pipeline 或旧 PE/DCF/工作簿模块；
- 普通 A 股及港美股（或旧无 workflow 字段的 run_state.json）直接交由既有 valuation.pipeline.main 执行。
"""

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
    logs_dir,
)
from valuation.shared.markets import market_of
from valuation.shared.state import load_state, new_state, save_state


def _find_run(token: str) -> Path:
    as_path = Path(token)
    if (as_path / "run_state.json").exists():
        return as_path.resolve()
    direct = OUTPUT_DIR / token
    if (direct / "run_state.json").exists():
        return direct
    matches = sorted(
        path.parent
        for path in OUTPUT_DIR.rglob("run_state.json")
        if token == path.parent.name
        or (token in path.parent.name and not path.is_relative_to(BATCH_OUTPUT_DIR))
    )
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"找不到建模目录: {token}")
    names = ", ".join(path.name for path in matches)
    raise SystemExit(f"建模目录不唯一: {token} -> {names}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="估值模型：支持独立金融 P/B 与既有经营预测 PE/DCF")
    parser.add_argument("--ticker", default="")
    parser.add_argument("--name", default="")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--resume", default="", help="续跑已有运行 ID 或绝对路径")
    location.add_argument("--run-dir", type=Path, help="为新任务指定尚不存在的输出目录")
    parser.add_argument(
        "--method",
        choices=("auto", "pe", "pb"),
        default="auto",
        help="估值流程：auto（按证券与行业自动分流）、pe（既有经营预测流程）、pb（独立金融 P/B 流程）",
    )
    parser.add_argument("--annual-parent-mapping", type=Path, help="读入有披露依据的年度分部映射 JSON（仅 PE 流程）")
    parser.add_argument("--rebuild-only", action="store_true")
    methods = parser.add_mutually_exclusive_group()
    methods.add_argument("--with-dcf", action="store_true", help="为旧任务启用DCF并重跑后续阶段（仅 PE 流程）")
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


def _pe_passthrough_args(args: argparse.Namespace, *, resume_dir: Path | None = None) -> list[str]:
    out: list[str] = []
    if resume_dir is not None:
        out.extend(["--resume", str(resume_dir)])
    elif args.resume:
        out.extend(["--resume", args.resume])
    else:
        out.extend(["--ticker", args.ticker, "--name", args.name])
        if args.run_dir is not None:
            out.extend(["--run-dir", str(args.run_dir)])
    if args.annual_parent_mapping is not None:
        out.extend(["--annual-parent-mapping", str(args.annual_parent_mapping)])
    if args.rebuild_only:
        out.append("--rebuild-only")
    if args.with_dcf:
        out.append("--with-dcf")
    if args.pe_only:
        out.append("--pe-only")
    return out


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
    state["workflow"] = "pending"
    state["failure"] = failure
    save_state(run_dir, state)
    dump_json(logs_dir(run_dir) / "repair" / "route" / "stage_failure.json", failure)


def _route_and_dispatch(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    run_dir: Path,
    state: dict[str, Any],
    *,
    forced_method: str | None = None,
) -> int:
    from valuation.pb.routing import RoutingError, classify_security

    with exclusive_file_lock(logs_dir(run_dir) / ".pipeline.lock"):
        state["current_stage"] = "route"
        state["status"] = "running"
        state.pop("failure", None)
        save_state(run_dir, state)
        try:
            evidence = classify_security(
                state["ticker"],
                state["company"],
                run_dir=run_dir,
                forced_method=forced_method,
            )
        except RoutingError as exc:
            _record_route_failure(run_dir, state, exc)
            print(f"route FAIL: {exc}")
            return 1

        workflow = evidence["workflow"]
        state["workflow"] = workflow
        state["industry"] = evidence["industry"]
        state["route_evidence"] = "route_evidence.json"
        if workflow == "pb":
            state["completed"] = sorted({*state.get("completed", []), "route"})
        save_state(run_dir, state)

        if workflow == "pb":
            _assert_no_pe_only_options(args, parser)
            from valuation.pb.workflow import run_pb
            return run_pb(run_dir, state, rebuild_only=args.rebuild_only)

    # 释放锁后再交由既有 PE 流程继续（valuation.pipeline.main 会自行获取同一把锁）
    from valuation.pipeline import main as pe_main
    return pe_main(_pe_passthrough_args(args, resume_dir=run_dir))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    # 1. 续跑：严格以 run_state.json 已保存的 workflow 为准
    if args.resume:
        run_dir = _find_run(args.resume)
        state = load_state(run_dir)
        workflow = state.get("workflow")
        if workflow == "pb":
            _assert_no_pe_only_options(args, parser)
            from valuation.pb.workflow import run_pb
            with exclusive_file_lock(logs_dir(run_dir) / ".pipeline.lock"):
                state = load_state(run_dir)
                return run_pb(run_dir, state, rebuild_only=args.rebuild_only)
        if workflow == "pending":
            forced = args.method if args.method in ("pb", "pe") else None
            return _route_and_dispatch(args, parser, run_dir, state, forced_method=forced)
        # 既有无 workflow 字段或 workflow == "pe" 的运行：原样交给既有 PE 流程
        from valuation.pipeline import main as pe_main
        return pe_main(_pe_passthrough_args(args))

    # 2. 新建运行参数校验
    if not (args.ticker and args.name):
        parser.error("需要同时提供 --ticker 与 --name")

    if args.method == "pe":
        from valuation.pipeline import main as pe_main
        return pe_main(_pe_passthrough_args(args))

    if args.method == "pb":
        _assert_no_pe_only_options(args, parser)
        run_dir, run_id = _allocate_run_dir(args.ticker, args.run_dir)
        state = new_state(
            run_id,
            ticker=args.ticker,
            company=args.name,
            dcf_enabled=False,
            workflow="pending",
        )
        save_state(run_dir, state)
        print(f"run_id={run_id}")
        print(f"run_dir={run_dir}")
        return _route_and_dispatch(args, parser, run_dir, state, forced_method="pb")

    # args.method == "auto"
    if market_of(args.ticker) != "A":
        from valuation.pipeline import main as pe_main
        return pe_main(_pe_passthrough_args(args))

    run_dir, run_id = _allocate_run_dir(args.ticker, args.run_dir)
    state = new_state(
        run_id,
        ticker=args.ticker,
        company=args.name,
        dcf_enabled=not args.pe_only,
        workflow="pending",
    )
    save_state(run_dir, state)
    print(f"run_id={run_id}")
    print(f"run_dir={run_dir}")
    return _route_and_dispatch(args, parser, run_dir, state, forced_method=None)


if __name__ == "__main__":
    raise SystemExit(main())
