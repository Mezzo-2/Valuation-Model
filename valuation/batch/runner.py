from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
from collections import Counter, deque
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from valuation.shared.io import BATCH_OUTPUT_DIR, PROJECT_ROOT, artifacts_dir, dossier_path, dump_json, load_json, resolve_run_path
from valuation.shared.state import ITEM_STORE_VERSION, STATE_NAME, load_state

DEFAULT_CASES = Path(__file__).with_name("cases.json")
SHANGHAI = ZoneInfo("Asia/Shanghai")
RESULT_FIELDS = (
    "ticker", "name", "method", "status", "valuation_status", "rating", "upside_pct", "stage", "error",
    "elapsed_seconds", "total_elapsed_seconds", "dcf_status", "run_id", "workbook", "log",
    "industry", "purpose",
)


def load_cases(path: Path) -> list[dict]:
    cases = load_json(path)["cases"]
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases 必须是非空列表")
    seen = set()
    for case in cases:
        ticker, name = case["ticker"], case["name"]
        if not isinstance(ticker, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", ticker):
            raise ValueError(f"无效的股票代码 {ticker!r}，请使用字符串")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{ticker} 缺少股票名称")
        if ticker.casefold() in seen:
            raise ValueError(f"重复股票代码 {ticker}")
        seen.add(ticker.casefold())
    return cases


def with_total_elapsed(entry: dict, previous: dict) -> dict:
    total = previous.get("total_elapsed_seconds")
    elapsed = entry.get("elapsed_seconds")
    if elapsed is not None:
        total = round((total or 0) + elapsed, 2)
    if total is None:
        return entry
    return {**entry, "total_elapsed_seconds": total}


def load_latest(log: Path) -> dict:
    latest = {}
    with log.open("a+b") as stream:
        stream.seek(0)
        while line := stream.readline():
            if not line.endswith(b"\n"):
                # 进程意外退出时可能留下未写完的最后一条记录。
                stream.truncate(stream.tell() - len(line))
                break
            entry = json.loads(line)
            ticker = entry["ticker"]
            latest[ticker] = with_total_elapsed(entry, latest.get(ticker, {}))
    return latest


def record(log: Path, latest: dict, entry: dict) -> dict:
    ticker = entry["ticker"]
    entry = with_total_elapsed(entry, latest.get(ticker, {}))
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    latest[ticker] = entry
    return entry


def write_results(batch_dir: Path, cases: list[dict], latest: dict) -> None:
    path = batch_dir / "results.csv"
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, RESULT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for case in cases:
            entry = latest.get(case["ticker"], {**case, "status": "pending"})
            upside = entry.get("upside")
            writer.writerow({**case, **entry, "upside_pct": f"{upside:.2%}" if upside is not None else ""})
    temporary.replace(path)


def run_model(case: dict, run_dir: Path, log: Path, timeout: float | None, lock_fd: int) -> int:
    command = [sys.executable, "-u", "-m", "valuation"]
    if (run_dir / STATE_NAME).is_file():
        command.extend(["--resume", str(run_dir)])
    else:
        command.extend(["--ticker", case["ticker"], "--name", case["name"], "--run-dir", str(run_dir)])

    # 模型进程继承批次锁。批测进程意外退出时，正在写断点的模型仍持有锁。
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("xb") as stream, subprocess.Popen(
        command, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True, pass_fds=(lock_fd,),
    ) as process:
        try:
            return process.wait(timeout=timeout)
        finally:
            if process.returncode != 0:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


def log_context(log: Path) -> tuple[str, str]:
    stage = "init"
    tail = deque(maxlen=2)
    with suppress(OSError):
        with log.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if message := line.strip():
                    if match := re.fullmatch(r"== ([a-z_]+) ==", message):
                        stage = match[1]
                        tail.clear()
                    else:
                        tail.append(message[-1000:])
    if len(tail) == 2 and re.fullmatch(r"[a-z_]+ failed with -?\d+", tail[-1]):
        return stage, f"{tail[-1]} | {tail[0]}"
    return stage, tail[-1] if tail else ""


def verified_result(batch_dir: Path, run_dir: Path, ticker: str) -> dict:
    state = load_state(run_dir)
    if state.get("ticker") != ticker or state.get("status") != "done" or "certify" not in state.get("completed", []):
        raise ValueError("运行状态未确认该股票已完成验表")
    certify_path = artifacts_dir(run_dir) / "certify.json"
    certify = load_json(certify_path)
    if certify.get("pass") is not True or certify.get("calc_fails") != []:
        raise ValueError("计算验表未通过，请查看 certify.json")
    workbook = resolve_run_path(run_dir, state["workbook"])
    if workbook.parent != artifacts_dir(run_dir).resolve() or workbook.suffix != ".xlsx":
        raise ValueError("工作簿路径与当前运行目录不匹配")
    for artifact in (workbook, dossier_path(run_dir)):
        if not artifact.is_file() or artifact.stat().st_size == 0:
            raise ValueError(f"缺少有效产物 {artifact.name}")
    snapshot = load_json(artifacts_dir(run_dir) / "snapshot.json")
    if state.get("business_type") == "financial" or snapshot.get("method") == "pb":
        if snapshot.get("ticker") != ticker:
            raise ValueError("P/B 估值快照股票代码不匹配")
        v_status = snapshot.get("valuation_status") or "insufficient_data"
        val_block = snapshot.get("valuation") or {}
        if v_status == "forward_valued":
            rating, upside = val_block.get("rating"), val_block.get("upside")
            if rating not in ("买入", "观察"):
                raise ValueError("P/B 估值快照缺少有效评级")
            if type(upside) not in (int, float) or not math.isfinite(upside):
                raise ValueError("P/B 估值快照的上行空间无效")
            return {
                "method": "pb", "status": "success", "valuation_status": v_status,
                "stage": "certify", "rating": rating, "upside": upside,
                "workbook": str(workbook.relative_to(batch_dir)), "dcf_status": "not_applicable",
                "dcf_gaps": [], "format_warnings": certify.get("format_fails", []),
                "data_warnings": certify.get("data_warnings", []),
            }
        missing_msg = "；".join(snapshot.get("missing_items") or ["缺少前瞻估值必要输入"])
        return {
            "method": "pb", "status": "insufficient_data", "valuation_status": v_status,
            "stage": "certify", "rating": "", "upside": None, "error": missing_msg,
            "workbook": str(workbook.relative_to(batch_dir)), "dcf_status": "not_applicable",
            "dcf_gaps": [], "format_warnings": certify.get("format_fails", []),
            "data_warnings": certify.get("data_warnings", []),
        }

    if snapshot.get("valuation_status") == "insufficient_data":
        if snapshot.get("ticker") != ticker:
            raise ValueError("估值快照股票代码不匹配")
        return {
            "method": "pe", "status": "insufficient_data", "valuation_status": "insufficient_data",
            "stage": "certify", "rating": "", "upside": None,
            "error": "；".join(snapshot.get("missing_items", [])),
            "workbook": str(workbook.relative_to(batch_dir)), "dcf_status": "not_applicable",
            "dcf_gaps": [], "format_warnings": certify.get("format_fails", []),
            "data_warnings": certify.get("data_warnings", []),
        }
    rating, upside = snapshot["valuation"]["rating"], snapshot["valuation"]["upside"]
    if snapshot.get("ticker") != ticker or rating not in ("买入", "观察"):
        raise ValueError("估值快照缺少有效评级或股票代码不匹配")
    if type(upside) not in (int, float) or not math.isfinite(upside):
        raise ValueError("估值快照的上行空间无效")
    dcf = snapshot.get("dcf") or {}
    return {
        "method": "pe", "status": "success", "valuation_status": "forward_valued",
        "stage": "certify", "rating": rating, "upside": upside,
        "workbook": str(workbook.relative_to(batch_dir)), "dcf_status": dcf.get("status"),
        "dcf_gaps": dcf.get("gaps", []), "format_warnings": certify.get("format_fails", []),
        "data_warnings": certify.get("data_warnings", []),
    }


def run_attempt(batch_dir: Path, case: dict, entry: dict, timeout: float | None, lock_fd: int) -> dict:
    run_dir = batch_dir / entry["run_dir"]
    log = batch_dir / entry["log"]
    start = monotonic()
    exit_code = None
    try:
        exit_code = run_model(case, run_dir, log, timeout, lock_fd)
        if exit_code == 0:
            outcome = verified_result(batch_dir, run_dir, case["ticker"])
        else:
            stage, message = log_context(log)
            outcome = {"status": "failed", "stage": stage, "error": message or f"退出码 {exit_code}"}
    except subprocess.TimeoutExpired as exc:
        stage, _ = log_context(log)
        outcome = {"status": "failed", "stage": stage, "error": f"单股运行超过 {exc.timeout:g} 秒"}
    except KeyboardInterrupt:
        stage, _ = log_context(log)
        outcome = {"status": "interrupted", "stage": stage, "error": "用户中断批次"}
    except Exception as exc:
        stage = "result_validation" if exit_code == 0 else "init"
        outcome = {"status": "failed", "stage": stage, "error": f"{type(exc).__name__}: {exc}"}
    return {
        **entry, **outcome, "exit_code": exit_code, "elapsed_seconds": round(monotonic() - start, 2),
        "finished_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
    }


def run_batch(batch_dir: Path, cases: list[dict], retry_failed: bool, timeout: float | None, lock_fd: int) -> int:
    log = batch_dir / "batch.log.jsonl"
    latest = load_latest(log)
    write_results(batch_dir, cases, latest)
    selected = {"failed"} if retry_failed else {"pending", "running", "interrupted"}
    for case in cases:
        ticker = case["ticker"]
        previous = latest.get(ticker, {})
        if previous.get("status", "pending") not in selected:
            continue
        attempt = previous.get("attempt", 0) + 1
        case_dir = batch_dir / "runs" / ticker
        run_id = f"{batch_dir.name}_{ticker}_{attempt:03d}"
        run_dir = case_dir / run_id
        if previous.get("run_dir"):
            checkpoint = batch_dir / previous["run_dir"]
            if (checkpoint / STATE_NAME).is_file():
                run_dir = checkpoint
        entry = {
            "ticker": ticker, "name": case["name"], "attempt": attempt, "status": "running",
            "run_id": run_dir.name, "run_dir": str(run_dir.relative_to(batch_dir)),
            "log": str((case_dir / f"attempt_{attempt:03d}.log").relative_to(batch_dir)),
            "started_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        }
        record(log, latest, entry)
        print(f"[{ticker}] 第 {attempt} 次运行", flush=True)
        result = record(log, latest, run_attempt(batch_dir, case, entry, timeout, lock_fd))
        write_results(batch_dir, cases, latest)
        error = f" | {result['error']}" if result.get("error") else ""
        print(
            f"[{ticker}] {result['status']} | 本次耗时 {result['elapsed_seconds']:.2f} 秒"
            f" | 累计耗时 {result['total_elapsed_seconds']:.2f} 秒{error}",
            flush=True,
        )
        if result["status"] == "interrupted":
            return 130

    counts = Counter(latest.get(case["ticker"], {}).get("status", "pending") for case in cases)
    print(f"成功 {counts['success']}，失败 {counts['failed']}，其余 {len(cases) - counts['success'] - counts['failed']}")
    return int(counts["failed"] > 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="串行批测估值模型，单股失败后继续")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cases", type=Path, help="新批次的用例清单")
    mode.add_argument("--resume", metavar="BATCH_ID", help="恢复已有批次")
    parser.add_argument("--retry-failed", action="store_true", help="配合 --resume，仅补跑失败项")
    parser.add_argument("--timeout", type=float, metavar="SECONDS", help="可选的单股运行时长上限，默认不限时")
    args = parser.parse_args(argv)
    if args.retry_failed and not args.resume:
        parser.error("--retry-failed 需要同时指定 --resume")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout 必须为正数")

    try:
        if args.resume:
            if not re.fullmatch(r"\d{8}_\d{6}_[0-9a-f]{8}", args.resume):
                raise ValueError("无效的批次 ID")
            batch_dir = BATCH_OUTPUT_DIR / args.resume
            if load_json(batch_dir / "cases.json").get("item_store_version") != ITEM_STORE_VERSION:
                raise ValueError("该批次使用旧版运行格式，请新建批次")
            cases = load_cases(batch_dir / "cases.json")
        else:
            cases = load_cases(args.cases or DEFAULT_CASES)
            batch_id = datetime.now(SHANGHAI).strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8]
            batch_dir = BATCH_OUTPUT_DIR / batch_id
            batch_dir.mkdir(parents=True)
            dump_json(batch_dir / "cases.json", {"cases": cases, "item_store_version": ITEM_STORE_VERSION})

        with (batch_dir / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error(f"批次仍在运行 {batch_dir.name}")
            print(f"批次 {batch_dir.name}\n结果 {batch_dir / 'results.csv'}", flush=True)
            return run_batch(batch_dir, cases, args.retry_failed, args.timeout, lock.fileno())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130
