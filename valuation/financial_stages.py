from __future__ import annotations

from valuation.shared.io import evidence_dir

import json
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any

from valuation.methods.pb.calculate import calculate_pb
from valuation.methods.pb.peers import select_peer_candidates
from valuation.forecast.financial.financials import collect_and_normalize_pb_inputs, load_inputs
from valuation.forecast.financial.equity import build_pb_forecast
from valuation.report.financial import write_pb_dossier
from valuation.research.events import run_pb_research
from valuation.routing import classify_security
from valuation.forecast.financial.schema import (
    validate_forecast,
    validate_inputs,
    validate_research,
    validate_results,
)
from valuation.report.workbook.pb_checks import certify_pb_workbook
from valuation.report.workbook.financial_sheets import build_pb_workbook
from valuation.shared.io import (
    artifacts_dir,
    dump_json,
    load_json,
    logs_dir,
    relative_run_path,
    resolve_run_path,
)
from valuation.report.workbook import WorkbookArtifactError
from valuation.shared.state import CertificationFailure, save_failure, save_state


from valuation.shared.stages import STAGES

OPERATING_FILES = {
    "historical_fill": ("operating_history.json", ("pb_inputs.json", "facts.json", "split_plan.json", "segment_split_notes.json", "annual_parent_mapping.json")),
    "segment_research": ("operating_cards.json", ("operating_history.json", "pb_research.json")),
    "operating_cost": ("earnings.json", ("operating_cards.json", "pb_inputs.json", "facts.json")),
}


def _operating_version(root: Path, stage: str) -> str:
    output, dependencies = OPERATING_FILES[stage]
    files = [output, *dependencies]
    if stage == "segment_research":
        files.extend(str(p.relative_to(root)) for p in sorted((root / "work" / "items").glob("*/forecast.json")))
    version = _inputs_fingerprint(root, tuple(files))
    if stage == "segment_research":
        from valuation.forecast.financial import earnings
        from valuation.research import events
        from valuation.research.items import brief_agent, financial_methods, forecast_agent
        modules = (earnings, events, brief_agent, forecast_agent, financial_methods)
        version = _fingerprint([version, *(_file_sha256(Path(m.__file__)) for m in modules)])
    return version


def _fingerprint(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(raw).hexdigest()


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


def _analyst_version(run_dir: Path) -> str:
    from valuation.report import sources
    from valuation.report.research_dossier import analyst_agent

    return _fingerprint([
        _file_sha256(Path(module.__file__)) for module in (analyst_agent, sources)
    ] + [_inputs_fingerprint(run_dir, ("facts.json", "pb_inputs.json", "pb_results.json",
                                      "pb_research.json", "pb_forecast.json", "earnings.json", "deliverables/research_dossier.md",
                                      "summary_notes.json", "deliverables/snapshot.json"))])


def _pb_workbook_version(run_dir: Path, wb_path: Path) -> str:
    from valuation.report.workbook import cover, financial_sheets

    versions = {}
    for p in (
        Path(financial_sheets.__file__), Path(cover.__file__), run_dir / "summary_notes.json",
        wb_path,
        run_dir / "pb_inputs.json",
        run_dir / "facts.json",
        run_dir / "pb_research.json",
        run_dir / "pb_forecast.json",
        run_dir / "earnings.json",
        run_dir / "pb_results.json",
    ):
        digest = _file_sha256(p)
        if digest is not None:
            versions[p.name] = digest
    return _fingerprint(versions)


def _invalidate_from(run_dir: Path, state: dict[str, Any], stage: str) -> None:
    affected = set(STAGES[STAGES.index(stage):])
    state["completed"] = [s for s in state.get("completed", []) if s not in affected]
    state["status"] = "running"
    state.setdefault("gates", {}).pop("certify", None)
    save_state(run_dir, state)


def check_artifacts(run_dir: Path, state: dict[str, Any]) -> None:
    """续跑前校验各已完成阶段产物与指纹，自动定位失效的最早下游阶段。"""
    completed = list(state.get("completed") or [])
    fp_map = state.setdefault("pb_fingerprints", {})

    if "historical_financials" in completed:
        try:
            validate_inputs(load_inputs(run_dir))
        except Exception:
            _invalidate_from(run_dir, state, "historical_financials")
            return

    if "segment_split" in completed and not (run_dir / "split_plan.json").is_file():
        _invalidate_from(run_dir, state, "segment_split")
        return

    if "segment_research" in completed:
        try:
            validate_research(load_json(run_dir / "pb_research.json"))
        except Exception:
            _invalidate_from(run_dir, state, "segment_research")
            return

    for stage in OPERATING_FILES:
        if stage in completed or "operating_cost" in completed:
            if stage not in completed or fp_map.get(stage) != _operating_version(run_dir, stage):
                _invalidate_from(run_dir, state, stage)
                return

    if "operating_cost" in completed:
        expected_fp = _inputs_fingerprint(run_dir, ("pb_inputs.json", "facts.json", "pb_research.json", "earnings.json"))
        try:
            validate_forecast(load_json(run_dir / "pb_forecast.json"))
            if fp_map.get("forecast_inputs") and fp_map["forecast_inputs"] != expected_fp:
                _invalidate_from(run_dir, state, "operating_cost")
                return
        except Exception:
            _invalidate_from(run_dir, state, "operating_cost")
            return

    if "peer_valuation" in completed:
        expected_fp = _inputs_fingerprint(run_dir, ("pb_inputs.json", "facts.json", "pb_forecast.json", "earnings.json"))
        try:
            validate_results(load_json(run_dir / "pb_results.json"))
            if fp_map.get("calculate_inputs") and fp_map["calculate_inputs"] != expected_fp:
                _invalidate_from(run_dir, state, "peer_valuation")
                return
        except Exception:
            _invalidate_from(run_dir, state, "peer_valuation")
            return

    if "dcf" in completed and not (run_dir / "dcf_not_applicable.json").is_file():
        _invalidate_from(run_dir, state, "dcf")
        return

    if "research_dossier" in completed:
        if fp_map.get("analyst") != _analyst_version(run_dir):
            _invalidate_from(run_dir, state, "research_dossier")
            return

    if "build" in completed:
        wb = resolve_run_path(run_dir, state["workbook"]) if state.get("workbook") else None
        if wb is None or not wb.is_file() or state.get("workbook_version") != _pb_workbook_version(run_dir, wb):
            _invalidate_from(run_dir, state, "build")
            return

    if "certify" in completed:
        cert_path = artifacts_dir(run_dir) / "certify.json"
        try:
            cert = load_json(cert_path)
            if cert.get("pass") is not True or cert.get("calc_fails") != []:
                _invalidate_from(run_dir, state, "certify")
        except Exception:
            _invalidate_from(run_dir, state, "certify")


def schedule_workbook_rebuild(run_dir: Path, state: dict, reason: str) -> None:
    dump_json(logs_dir(run_dir) / "repair" / "certify" / "rebuild.json",
              {"reason": reason, "recovery_stage": "build"})
    _invalidate_from(run_dir, state, "build")


def _publish_pb(
    run_dir: Path, state: dict[str, Any], inputs: dict[str, Any],
    research: dict[str, Any], forecast: dict[str, Any], results: dict[str, Any],
) -> Path:
    dossier = write_pb_dossier(run_dir, inputs=inputs, research=research, forecast=forecast, results=results, offline=True)
    wb_path = build_pb_workbook(run_dir, inputs=inputs, research=research, forecast=forecast, results=results)
    state["workbook"] = relative_run_path(run_dir, wb_path)
    state["dossier"] = relative_run_path(run_dir, dossier)
    state["workbook_version"] = _pb_workbook_version(run_dir, wb_path)
    return wb_path


def _certify_pb(
    run_dir: Path, state: dict[str, Any], wb_path: Path, *, show_format_warnings: bool = False,
) -> list[str]:
    report = certify_pb_workbook(run_dir, wb_path)
    dump_json(artifacts_dir(run_dir) / "certify.json", report)
    if show_format_warnings and report.get("format_fails"):
        print("certify format:")
        for item in report["format_fails"]:
            print("  -", item)
    calc_fails = report.get("calc_fails") or []
    gates = state.setdefault("gates", {})
    gates["certify"] = "FAIL" if calc_fails else "PASS"
    gates["valuation"] = "COMPLETE" if report.get("valuation_complete") else "INCOMPLETE"
    label = "完整" if report.get("valuation_complete") else "未完成"
    print(f"估值{label}  {report.get('valuation_status')}")
    return calc_fails


def rebuild_pb(run_dir: Path, state: dict[str, Any]) -> int:
    """仅用本地已落盘的 pb_inputs / pb_research / pb_forecast 重算结果、工作簿、底稿与验表。"""
    print("== pb rebuild-only ==", flush=True)
    inputs = load_inputs(run_dir)
    research = load_json(run_dir / "pb_research.json")
    forecast = load_json(run_dir / "pb_forecast.json")
    validate_inputs(inputs)
    validate_research(research)
    validate_forecast(forecast)

    # 若研究资料变化而预测尚未随研究刷新，阻止用旧假设匹配新证据
    fp_map = state.setdefault("pb_fingerprints", {})
    for stage in OPERATING_FILES:
        if stage in fp_map and fp_map[stage] != _operating_version(run_dir, stage):
            raise ValueError(f"{stage} 输入或产物变化，请先续跑")
    research_fp = _file_sha256(run_dir / "pb_research.json")
    if fp_map.get("research_sha256") and research_fp and fp_map["research_sha256"] != research_fp:
        raise ValueError("pb_research.json 已变更，请先重新执行 forecast 阶段后再重建")

    results = calculate_pb(inputs, forecast)
    validate_results(results)
    dump_json(run_dir / "pb_results.json", results)
    fp_map["calculate_inputs"] = _inputs_fingerprint(run_dir, ("pb_inputs.json", "facts.json", "pb_forecast.json", "earnings.json"))
    dump_json(run_dir / "dcf_not_applicable.json", {"applicable": False, "reason": "金融企业使用年度普通股权益，不适用 DCF"})

    wb_path = _publish_pb(run_dir, state, inputs, research, forecast, results)
    calc_fails = _certify_pb(run_dir, state, wb_path)
    if calc_fails:
        state["current_stage"] = "certify"
        state["completed"] = [s for s in state.get("completed", []) if s != "certify"]
        exc = CertificationFailure(calc_fails)
        save_failure(run_dir, state, exc)
        return exc.code

    state["completed"] = list(STAGES)
    state["status"] = "done"
    state.pop("failure", None)
    save_state(run_dir, state)
    print(f"certify PASS  {wb_path}")
    return 0


def _ensure_research_facts(run_dir: Path) -> dict[str, Any]:
    from valuation.financial_data.research_view import attach_research_view

    facts_path = run_dir / "facts.json"
    if facts_path.is_file():
        facts = attach_research_view(load_json(facts_path))
        dump_json(facts_path, facts)
        return facts
    inputs = load_inputs(run_dir)
    facts = attach_research_view({
        "ticker": inputs["security"]["ticker"],
        "company": inputs["security"]["company"],
        "full_code": inputs["security"].get("canonical_code") or inputs["security"]["ticker"],
        "historical_annual": inputs.get("historical_annual") or [],
        "latest_interim": inputs.get("latest_interim"),
        "hist_periods": [row.get("period_label") for row in inputs.get("historical_annual") or []],
        "forecast_periods": [f"{year}E" for year in inputs.get("forecast_years") or []],
        "currency": (inputs.get("market") or {}).get("reporting_currency") or (inputs.get("market") or {}).get("currency") or "CNY",
        "unit": "亿元",
        "as_of": inputs.get("valuation_date"),
        "market": inputs.get("market") or {},
    })
    dump_json(facts_path, facts)
    return facts


def _enrich_financial_notes(notes: dict, inputs: dict) -> dict:
    from valuation.forecast.financial.earnings import operating_history

    history = operating_history(inputs, notes=notes)
    periods = list(history.get("periods") or [])
    existing = {str(item.get("name") or "") for item in notes.get("final_segments") or []}
    sources = list(notes.get("sources") or [])
    if not sources:
        sources = [{"source_id": "S1", "source_title": "合并报表", "summary": "已披露科目与拆分回填"}]
        notes["sources"] = sources
    for line in history.get("lines") or []:
        name = str(line.get("name") or "")
        if not name:
            continue
        payload = {
            "name": name,
            "item_id": line.get("item_id") or name,
            "kind": line.get("kind") or "收入",
            "parent": "",
            "historical_revenue": {
                period: value for period, value in zip(periods, line.get("actual") or [])
            },
            "data_quality": {
                period: "有据可查" if value is not None else "推算"
                for period, value in zip(periods, line.get("actual") or [])
            },
            "source_refs": ["S1"],
            "note": "[有据可查] 来自当版拆分计划或已披露报表",
        }
        if name in existing:
            for item in notes.get("final_segments") or []:
                if item.get("name") == name:
                    item.setdefault("kind", payload["kind"])
                    item.setdefault("item_id", payload["item_id"])
            continue
        notes.setdefault("final_segments", []).append(payload)
        existing.add(name)
    return notes


def _ensure_research(run_dir: Path, state: dict[str, Any], mcp: Any) -> None:
    fp_map = state.setdefault("pb_fingerprints", {})
    if (run_dir / "pb_research.json").is_file():
        research = load_json(run_dir / "pb_research.json")
        validate_research(research)
    else:
        research = run_pb_research(pb_inputs=load_inputs(run_dir), run_dir=run_dir, mcp=mcp)
        validate_research(research)
    if research.get("retrieval_status") == "failed":
        raise RuntimeError("经营检索全部失败，请检查 evidence/mcp/pb_research 后续跑")
    sha = _file_sha256(run_dir / "pb_research.json")
    if sha:
        fp_map["research_sha256"] = sha


def run_stage(
    stage: str,
    run_dir: Path,
    state: dict[str, Any],
    *,
    mcp: Any = None,
) -> None:
    fp_map = state.setdefault("pb_fingerprints", {})
    if stage == "historical_financials":
        if not (run_dir / "route_evidence.json").is_file():
            evidence = classify_security(
                state["ticker"], state["company"], run_dir=run_dir, mcp=mcp, forced_method="pb",
            )
            state["industry"] = evidence["industry"]
            state["route_evidence"] = "route_evidence.json"
        else:
            evidence = load_json(run_dir / "route_evidence.json")
        try:
            validate_inputs(load_inputs(run_dir))
        except Exception:
            collect_and_normalize_pb_inputs(
                ticker=state["ticker"], company=state["company"], route_evidence=evidence,
                run_dir=run_dir, mcp=mcp,
                peer_candidates=[],
            )
            validate_inputs(load_inputs(run_dir))
        from valuation.financial_data.fx import ensure_valuation_fx
        fx = ensure_valuation_fx(run_dir, required=False)
        if fx:
            inputs = load_inputs(run_dir)
            market = dict(inputs.get("market") or {})
            market["报表币种兑交易币种"] = fx["rate"]
            market["reporting_to_trading_fx"] = fx["rate"]
            facts = load_json(run_dir / "facts.json")
            facts["market"] = {**(facts.get("market") or {}), **market}
            dump_json(run_dir / "facts.json", facts)
    elif stage == "segment_split":
        _ensure_research_facts(run_dir)
        from valuation.research.split.collect import run_live_split
        run_live_split(run_dir)
    elif stage == "historical_fill":
        from valuation.forecast.financial.earnings import operating_history
        from valuation.research.split.history_agent import run_live_hist_fill
        _ensure_research_facts(run_dir)
        inputs = load_inputs(run_dir)
        notes = run_live_hist_fill(run_dir)
        notes = _enrich_financial_notes(notes, inputs)
        dump_json(run_dir / "segment_split_notes.json", notes)
        history = operating_history(inputs, notes=notes)
        dump_json(run_dir / "operating_history.json", history)
        fp_map[stage] = _operating_version(run_dir, stage)
    elif stage == "segment_research":
        from valuation.forecast.financial.earnings import forecast_lines
        _ensure_research(run_dir, state, mcp)
        inputs = load_inputs(run_dir)
        from valuation.research.events import search_item_announcements
        cards = forecast_lines(
            inputs, load_json(run_dir / "operating_history.json"),
            load_json(run_dir / "pb_research.json"), run_dir,
            search=search_item_announcements(mcp, inputs["valuation_date"], evidence_dir(run_dir) / "mcp"),
            live_research=(run_dir / "segment_split_notes.json").is_file(),
        )
        dump_json(run_dir / "operating_cards.json", cards)
        fp_map[stage] = _operating_version(run_dir, stage)
    elif stage == "operating_cost":
        from valuation.forecast.financial.earnings import consolidate
        from valuation.research.items.gather import gather_financial
        inputs = load_inputs(run_dir)
        cards = load_json(run_dir / "operating_cards.json")
        plan = load_json(run_dir / "split_plan.json") if (run_dir / "split_plan.json").is_file() else {"items": []}
        if (run_dir / "segment_split_notes.json").is_file():
            notes = load_json(run_dir / "segment_split_notes.json")
            plan = {**plan, "final_segments": notes.get("final_segments") or plan.get("segments") or []}
        gathered = gather_financial(plan, cards)
        dump_json(run_dir / "items_gather.json", gathered)
        for key, reason in (("missing", "缺少本轮预测卡"), ("duplicate", "任务或预测卡重复"),
                            ("unexpected", "预测卡不在本轮清单")):
            if gathered[key]:
                cards.setdefault("gaps", []).append(f"{reason}：{'、'.join(gathered[key])}")
        earnings = consolidate(cards, inputs)
        dump_json(run_dir / "earnings.json", earnings)
        research = load_json(run_dir / "pb_research.json")
        forecast = build_pb_forecast(pb_inputs=inputs, pb_research=research, run_dir=run_dir, earnings=earnings)
        validate_forecast(forecast)
        fp_map[stage] = _operating_version(run_dir, stage)
        fp_map["forecast_inputs"] = _inputs_fingerprint(
            run_dir, ("pb_inputs.json", "facts.json", "pb_research.json", "earnings.json"),
        )
    elif stage == "peer_valuation":
        inputs = load_inputs(run_dir)
        forecast = load_json(run_dir / "pb_forecast.json")
        if not (forecast.get("starting_point") or {}).get("is_full_year", False):
            raise ValueError("季度起算预测不能编译年度模型，请重做经营预测")
        peer_rows = forecast.get("peers") or inputs.get("peers") or []
        if not peer_rows and (run_dir / "earnings.json").is_file():
            sec = inputs.get("security") or {}
            sector = str(sec.get("sector") or "")
            subsector = str(sec.get("subsector") or sector)
            from valuation.methods.pe.peer_valuation.peer_agent import nominate_pb_peers
            from valuation.forecast.financial.financials import collect_pb_peers
            nominated = nominate_pb_peers(
                {
                    "ticker": state["ticker"],
                    "company": state.get("company") or state["ticker"],
                    "market_type": state.get("market") or "",
                    "sector": sector,
                    "subsector": subsector,
                },
                run_dir=run_dir,
                mcp=mcp,
            )
            candidates = select_peer_candidates(sector, subsector, state["ticker"], candidates=nominated)
            if candidates:
                collect_pb_peers(inputs, candidates, run_dir=run_dir, mcp=mcp)
                research = load_json(run_dir / "pb_research.json")
                earnings = load_json(run_dir / "earnings.json")
                forecast = build_pb_forecast(pb_inputs=inputs, pb_research=research, run_dir=run_dir, earnings=earnings)
                validate_forecast(forecast)
                for op_stage in OPERATING_FILES:
                    if op_stage in (state.get("completed") or []):
                        fp_map[op_stage] = _operating_version(run_dir, op_stage)
                fp_map["forecast_inputs"] = _inputs_fingerprint(
                    run_dir, ("pb_inputs.json", "facts.json", "pb_research.json", "earnings.json"),
                )
                peer_rows = forecast.get("peers") or inputs.get("peers") or []
        override = forecast.get("target_pb_override") or {}
        if override.get("value") is None and len(peer_rows) >= 2:
            from valuation.methods.pe.peer_valuation.peer_agent import run_live_pb_peers
            pb_judgment = run_live_pb_peers(inputs, forecast, run_dir=run_dir, mcp=mcp)
            if pb_judgment and pb_judgment.get("value"):
                forecast["target_pb_override"] = {
                    "value": pb_judgment["value"],
                    "basis": pb_judgment["basis"],
                    "event_refs": pb_judgment.get("event_refs") or [],
                }
                reason_by_key: dict[str, str] = {}
                for item in pb_judgment.get("core") or []:
                    if not isinstance(item, dict):
                        continue
                    reason = str(item.get("note") or item.get("reason") or "").strip()
                    if not reason:
                        continue
                    for k in (item.get("ticker"), item.get("name")):
                        if k:
                            reason_by_key[str(k).strip().upper()] = reason
                if reason_by_key:
                    for p in forecast.get("peers") or []:
                        if not isinstance(p, dict):
                            continue
                        matched = (
                            reason_by_key.get(str(p.get("ticker") or "").strip().upper())
                            or reason_by_key.get(str(p.get("name") or "").strip().upper())
                        )
                        if matched:
                            p["note"] = matched
                dump_json(run_dir / "pb_forecast.json", forecast)
        results = calculate_pb(inputs, forecast)
        validate_results(results)
        dump_json(run_dir / "pb_results.json", results)
        fp_map["calculate_inputs"] = _inputs_fingerprint(run_dir, ("pb_inputs.json", "facts.json", "pb_forecast.json", "earnings.json"))
    elif stage == "dcf":
        dump_json(run_dir / "dcf_not_applicable.json", {
            "applicable": False,
            "reason": "金融企业使用年度普通股权益，不适用 DCF",
        })
    elif stage == "research_dossier":
        inputs = load_inputs(run_dir)
        research = load_json(run_dir / "pb_research.json")
        forecast = load_json(run_dir / "pb_forecast.json")
        results = load_json(run_dir / "pb_results.json")
        dossier = write_pb_dossier(run_dir, inputs=inputs, research=research, forecast=forecast, results=results)
        state["dossier"] = relative_run_path(run_dir, dossier)
        fp_map["analyst"] = _analyst_version(run_dir)
    elif stage == "build":
        inputs = load_inputs(run_dir)
        research = load_json(run_dir / "pb_research.json")
        forecast = load_json(run_dir / "pb_forecast.json")
        results = load_json(run_dir / "pb_results.json")
        wb_path = build_pb_workbook(run_dir, inputs=inputs, research=research, forecast=forecast, results=results)
        state["workbook"] = relative_run_path(run_dir, wb_path)
        state["workbook_version"] = _pb_workbook_version(run_dir, wb_path)
        print(f"workbook: {wb_path}")
    elif stage == "certify":
        wb_path = resolve_run_path(run_dir, state["workbook"]) if state.get("workbook") else None
        if wb_path is None or not wb_path.is_file():
            raise WorkbookArtifactError("P/B 工作簿缺失")
        calc_fails = _certify_pb(run_dir, state, wb_path, show_format_warnings=True)
        if calc_fails:
            print("certify FAIL:")
            for item in calc_fails:
                print("  -", item)
            raise CertificationFailure(calc_fails)
        print(f"certify PASS  {wb_path}")
