"""Validate proposed artifact fixes before returning them to the owning stage."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError
from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.exceptions import IncompleteToolCall, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse, TextPart, ToolCallPart, ToolReturnPart

from valuation.research.contracts import SchemaError
from valuation.shared.io import dump_json, exclusive_file_lock, load_json, runtime_dir, safe_segment_filename


class RepairDecision(BaseModel):
    action: Literal["repair", "rerun", "unable"]
    target: str
    candidate: dict[str, Any] | None = None
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)


repair_agent = Agent(
    output_type=RepairDecision,
    retries=0,
    instructions=(
        "你是数据结构与业务规则修复助手。请根据报错信息、原草稿与已取得证据，给出修复决定（target 必须等于指定产物）：\n"
        "1. action=\"repair\"：修正草稿中的错误并提交完整的 candidate，尽量保留原草稿中已合理的有效内容，在 reason 简述修改点；evidence_refs 仅可填写输入 evidence 字典中已存在的键名（evidence 为空时必须填 []）。\n"
        "2. action=\"unable\"：仅在确实缺失决定性基础数据且无法通过合理假设补全时选用，写明所缺材料和恢复位置。\n"
        "3. 仅在输入明确列出可重跑步骤时选用 action=\"rerun\"。"
    ),
)


@dataclass
class RepairRequest:
    run_dir: Path
    stage: str
    target: str
    ticker: str
    company: str
    inputs: dict
    rules: str
    segment: str = ""
    evidence: dict = field(default_factory=dict)


T = TypeVar("T")


def fingerprint(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return sha256(data.encode("utf-8")).hexdigest()


def is_output_error(exc: UnexpectedModelBehavior) -> bool:
    return isinstance(exc, IncompleteToolCall) or exc.message.startswith("Exceeded maximum output retries")


def output_error_details(exc: UnexpectedModelBehavior) -> list[str]:
    errors = [exc.message]
    cause = exc.__cause__
    if cause is not None:
        retry_message = getattr(cause, "tool_retry", None)
        errors.append(str(getattr(retry_message, "content", None) or cause)[:4000])
    return errors


def capture_draft(messages: list, *, latest_only: bool = False) -> tuple[dict | None, list[dict]]:
    responses = [msg for msg in messages if isinstance(msg, ModelResponse)]
    raw = ModelMessagesTypeAdapter.dump_python(responses, mode="json")
    for response in reversed(responses[-1:] if latest_only else responses):
        for part in reversed(response.parts):
            if isinstance(part, ToolCallPart) and part.tool_name == "final_result":
                value = part.args
            elif isinstance(part, TextPart):
                value = part.content
            else:
                continue
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    continue
            if isinstance(value, dict):
                return value, raw
    return None, raw


class StructuredStep:
    """Share a single output correction across the business attempts for one artifact."""

    def __init__(self, schema, stage, target, deps, model, validate, log_messages, *, input_evidence=None):
        self.schema = schema
        self.stage = stage
        self.target = target
        self.deps = deps
        self.model = model
        self.validate = validate
        self.log_messages = log_messages
        self.output_retry = 1
        self.input_evidence = input_evidence or {}

    def run(self, agent, prompt):
        self.prompt = prompt
        with capture_run_messages() as messages:
            try:
                result = agent.run_sync(prompt, deps=self.deps, model=self.model,
                                        retries={"tools": 0, "output": self.output_retry})
            except UnexpectedModelBehavior as exc:
                if not is_output_error(exc) or getattr(self.deps, "run_dir", None) is None:
                    raise
                self.output_retry = 0
                draft, responses = capture_draft(messages, latest_only=True)
                self.tool_evidence = self._tool_evidence(messages)
                return self._repair(output_error_details(exc), draft, responses)
        all_messages = result.all_messages()
        self.log_messages(self.deps, all_messages)
        if any(getattr(part, "part_kind", None) == "retry-prompt"
               and getattr(part, "tool_name", None) in (None, "final_result")
               for message in all_messages for part in message.parts):
            self.output_retry = 0
        _, self.responses = capture_draft(all_messages)
        self.tool_evidence = self._tool_evidence(all_messages)
        return result.output

    @staticmethod
    def _tool_evidence(messages):
        returns = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        return {f"tool:{i}:{part.tool_name}": str(part.content)[:4000]
                for i, part in enumerate(returns[-8:], 1)}

    def repair_business(self, errors, draft):
        if getattr(self.deps, "run_dir", None) is None:
            raise SchemaError(errors)
        return self._repair(errors, draft.model_dump(), self.responses)

    def _repair(self, errors, draft, responses):
        deps = self.deps
        prompt = self.prompt
        evidence = {**self.input_evidence, **self.tool_evidence}
        request = RepairRequest(
            deps.run_dir, self.stage, self.target, deps.ticker, deps.company,
            inputs={"task": prompt, "evidence_version": fingerprint(evidence)},
            rules=("按指定结构修复本次输出。仅使用任务材料和已取得的证据。"
                   "无法确认的事实保留为缺口。"
                   + json.dumps(self.schema.model_json_schema(), ensure_ascii=False)),
            segment=getattr(deps, "segment", ""),
            evidence=evidence,
        )

        def validate(candidate, _decision):
            value = self.schema.model_validate(candidate)
            self.validate(value)
            return value

        try:
            return repair_artifact(request, model=self.model, errors=errors, draft=draft,
                                   original_responses=responses, validate=validate)
        except SchemaError as exc:
            # Keep the first actionable error in the subprocess failure summary.
            detail = next((error for error in errors[1:] if error), errors[0])
            raise SchemaError([*exc.errors, f"{self.target}: {detail[:400]}"]) from exc


def repair_artifact(
    request: RepairRequest,
    *,
    model,
    errors: list[str],
    draft: dict | None,
    original_responses: list[dict],
    validate: Callable[[dict, RepairDecision], T],
) -> T:
    """Return a valid candidate or leave the original failure and repair log available."""
    identity = fingerprint([request.stage, request.segment, request.target, request.inputs, request.rules])
    root = runtime_dir(request.run_dir) / "repair" / request.stage
    if request.segment:
        root /= safe_segment_filename(request.segment)
    root /= identity
    with exclusive_file_lock(root / ".lock"):
        return _repair_attempts(root, request, model, errors, draft, original_responses, validate)


def _repair_attempts(root: Path, request: RepairRequest, model, errors: list[str], draft: dict | None,
                     original_responses: list[dict], validate: Callable[[dict, RepairDecision], T]) -> T:
    failure = {
        "stage": request.stage, "segment": request.segment, "target": request.target,
        "errors": errors, "draft": draft, "original_responses": original_responses,
    }
    initial_path = root / "initial_failure.json"
    if not initial_path.exists():
        dump_json(initial_path, failure)
    dump_json(root / "latest_failure.json", failure)
    feedback = errors
    previous = None
    for attempt in (1, 2):
        path = root / f"attempt_{attempt}.json"
        if path.is_file():
            record = load_json(path)
            previous = record.get("decision")
            if record.get("status") == "accepted":
                try:
                    decision = RepairDecision.model_validate(previous)
                    saved_evidence = record["material"]["evidence"]
                    if any(saved_evidence[ref] != request.evidence.get(ref) for ref in decision.evidence_refs):
                        raise SchemaError(["上次候选引用的证据已变化，需重新核对"])
                    return _validate_decision(request, decision, validate)
                except (SchemaError, ValidationError) as exc:
                    feedback = _validation_errors(exc)
            elif record.get("status") == "unable":
                raise SchemaError(record["errors"])
            else:
                feedback = record.get("errors") or ["上次调用已发出，未取得有效决定"]
            continue

        prompt = {
            "company": request.company, "ticker": request.ticker, "stage": request.stage,
            "segment": request.segment, "target": request.target, "rules": request.rules,
            "initial_errors": errors, "previous_errors": feedback, "draft": draft,
            "previous_decision": previous, "inputs": request.inputs, "evidence": request.evidence,
            "failed_output": _response_excerpt(original_responses),
        }
        record = {"status": "started", "material": prompt, "recovery_stage": request.stage}
        dump_json(path, record)
        with capture_run_messages() as messages:
            try:
                decision = repair_agent.run_sync(json.dumps(prompt, ensure_ascii=False, default=str), model=model).output
            except UnexpectedModelBehavior as exc:
                if not is_output_error(exc):
                    dump_json(path, {**record, "status": "call_failed", "errors": output_error_details(exc)})
                    raise
                previous, record["responses"] = capture_draft(messages)
                feedback = output_error_details(exc)
                dump_json(path, {**record, "status": "rejected", "errors": feedback, "decision": previous})
                continue
            except Exception as exc:
                dump_json(path, {**record, "status": "call_failed", "errors": [f"{type(exc).__name__}: {exc}"]})
                raise

        previous = record["decision"] = decision.model_dump()
        if decision.target == request.target and decision.action == "unable":
            feedback = [*errors, decision.reason]
            dump_json(path, {**record, "status": "unable", "errors": feedback})
            raise SchemaError(feedback)
        try:
            result = _validate_decision(request, decision, validate)
        except (SchemaError, ValidationError) as exc:
            feedback = _validation_errors(exc)
            dump_json(path, {**record, "status": "rejected", "errors": feedback})
            continue
        record["changed_fields"] = sorted(
            key for key in (draft or {}).keys() | decision.candidate.keys()
            if key not in (draft or {}) or key not in decision.candidate or draft[key] != decision.candidate[key]
        )
        dump_json(path, {**record, "status": "accepted", "errors": []})
        print(f"[{request.stage}] {request.target} 修复候选已通过校验，记录：{path}", flush=True)
        return result

    raise SchemaError([*errors, "修复 Agent 两轮已用完", *feedback])


def _response_excerpt(responses: list[dict]) -> dict:
    if not responses:
        return {}
    response = responses[-1]
    parts = [part for part in response.get("parts", [])
             if part.get("part_kind") in {"text", "tool-call"}]
    text = json.dumps(parts, ensure_ascii=False, default=str)
    if len(text) > 24000:
        text = text[:12000] + "\n[…]\n" + text[-12000:]
    return {"parts": text, "finish_reason": response.get("finish_reason"),
            "model_name": response.get("model_name")}


def _validate_decision(request: RepairRequest, decision: RepairDecision, validate: Callable[[dict, RepairDecision], T]) -> T:
    if decision.action == "rerun":
        raise SchemaError(["本次由原步骤负责续跑，请提交候选或说明缺少的证据"])
    if decision.target != request.target or decision.candidate is None or decision.action != "repair":
        raise SchemaError([f"修复目标须为 {request.target}，并附完整候选"])
    unknown = sorted(set(decision.evidence_refs) - request.evidence.keys())
    if unknown:
        allowed = sorted(request.evidence.keys())
        hint = f"允许的键：{', '.join(allowed)}" if allowed else "当前 evidence 为空，请填 []"
        raise SchemaError([f"找不到候选引用的证据：{', '.join(unknown)}（{hint}）"])
    return validate(decision.candidate, decision)


def _validation_errors(exc: SchemaError | ValidationError) -> list[str]:
    if isinstance(exc, SchemaError):
        return exc.errors
    return [str(exc)]
