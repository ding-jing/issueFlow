#!/usr/bin/env python3
"""Generate and evaluate SmartLogger answers, then improve the project skill with OpenCode CLI.

This script invokes `opencode run`; it does not call an HTTP model API.
Exit codes: 0 = all cases pass, 1 = one or more cases fail, 2 = invalid input.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from check_responses import check_case, index_rows, read_jsonl

EVALUATION_DIR = Path(__file__).resolve().parent
ROOT = EVALUATION_DIR.parent
DEFAULT_CASES = EVALUATION_DIR / "cases.jsonl"
DEFAULT_OUTPUT = EVALUATION_DIR / "model_outputs.jsonl"
DEFAULT_TRACE = EVALUATION_DIR / "pipeline_trace.jsonl"
DEFAULT_LOG = EVALUATION_DIR / "pipeline.log"
ISSUE_ANALYSIS_SKILL = ROOT / ".opencode" / "skills" / "issue_analysis" / "SKILL.md"
LOGGER = logging.getLogger("smartlogger.pipeline")


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_model_json(text: str) -> dict[str, Any]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("model output did not contain a JSON object")
        value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("model output JSON must be an object")
    return value


def extract_text(stdout: str) -> tuple[str, str | None]:
    chunks: list[str] = []
    session_id: str | None = None
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            # Some OpenCode versions may emit plain text alongside JSON events.
            continue
        if not isinstance(event, dict):
            continue
        if event.get("sessionID") or event.get("sessionId"):
            session_id = str(event.get("sessionID") or event.get("sessionId"))
        part = event.get("part")
        if event.get("type") == "text" and isinstance(part, dict) and isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif isinstance(event.get("text"), str):
            chunks.append(event["text"])
        elif event.get("type") == "error":
            detail = event.get("error") or event.get("message") or "OpenCode emitted an error event"
            raise RuntimeError(str(detail))
    return "\n".join(chunks).strip(), session_id


def run_opencode(*, executable: str, prompt: str, files: list[Path], model: str | None,
                 agent: str | None, timeout: int, cwd: Path,
                 label: str = "OpenCode") -> tuple[str, str | None, float]:
    command = [executable, "run", "--format", "json", "--dir", str(cwd)]
    if model:
        command.extend(["--model", model])
    if agent:
        command.extend(["--agent", agent])
    # OpenCode's --file option accepts an array. Put the positional message
    # before those repeated flags so the final message cannot be consumed as
    # another --file value by its CLI argument parser.
    command.append(prompt)
    for path in files:
        command.extend(["--file", str(path)])
    started = time.monotonic()
    LOGGER.info("%s: 调用 OpenCode（model=%s, attachments=%d, timeout=%ss）",
                label, model or "默认模型", len(files), timeout)
    # Windows npm installs expose OpenCode through a .cmd shim. Batch files
    # need cmd.exe; list2cmdline quotes each argument without enabling shell
    # expansion in the prompt itself.
    invocation = command
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        invocation = ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline(command)]
    try:
        result = subprocess.run(
            invocation, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - started, 2)
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        LOGGER.error("%s: 超时（%.2fs）；stderr: %s", label, elapsed, str(stderr)[-1200:] or "<empty>")
        raise RuntimeError(f"OpenCode timeout after {timeout}s; stderr={str(stderr)[-3000:]}; stdout={str(stdout)[-1000:]}") from exc
    elapsed = round(time.monotonic() - started, 2)
    LOGGER.info("%s: OpenCode 进程结束（returncode=%d, %.2fs）", label, result.returncode, elapsed)
    try:
        output, session_id = extract_text(result.stdout)
    except Exception as exc:
        LOGGER.error("%s: 解析 OpenCode 事件失败：%s；stderr: %s", label, exc, result.stderr.strip()[-1200:] or "<empty>")
        raise RuntimeError(f"cannot parse OpenCode JSON events: {exc}; stderr={result.stderr.strip()[-2000:]}; stdout={result.stdout[-1000:]}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or output or f"opencode exited with code {result.returncode}"
        LOGGER.error("%s: OpenCode 失败（returncode=%d）；stderr: %s", label, result.returncode, detail[-1200:])
        raise RuntimeError(f"returncode={result.returncode}; stderr={result.stderr.strip()[-2000:]}; output={output[-1000:] or detail[-1000:]}")
    if not output:
        detail = result.stderr.strip() or "OpenCode returned no text content"
        LOGGER.error("%s: 未收到文本输出；stderr: %s", label, detail[-1200:])
        raise RuntimeError(f"OpenCode returned no text output; stderr={result.stderr.strip()[-2000:]}")
    LOGGER.info("%s: 收到输出（%d 字符, session=%s）", label, len(output), session_id or "unknown")
    return output, session_id, elapsed


def skill_prompt(stage: str, payload: dict[str, Any]) -> str:
    """Invoke the native project skill; keep policy text inside SKILL.md."""
    return (
        "@issue_analysis\n"
        "请调用项目技能 issue_analysis，严格按输入 JSON 的 stage 执行对应阶段，"
        "并只返回该技能规定的 JSON 结构。\n"
        f"输入 JSON：{compact_json({'stage': stage, **payload})}"
    )


def skill_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_skill_markdown(content: str) -> str:
    content = content.strip() + "\n"
    required = ["name: issue_analysis", "阶段：`generate`", "阶段：`review`", "阶段：`skill_update`"]
    if not content.startswith("---") or any(marker not in content for marker in required):
        raise ValueError("skill update is missing frontmatter or a required stage section")
    return content


def generalize_checker_issues(issues: list[str]) -> list[str]:
    """Avoid leaking case-specific gold labels/values into the reusable skill."""
    categories = (
        ("decision", "判断类别没有充分匹配案例事实；应基于现象、配置与证据重新判断。"),
        ("current value", "参数检查没有准确复述客户提供的当前配置值。"),
        ("parameter", "配置项检查不完整；对案例中相关参数说明含义、当前值、规则及现象关联。"),
        ("required concept", "答案遗漏关键判断要点；应覆盖案例中影响结论的必要条件。"),
        ("prohibited assertion", "答案含有资料不支持的断言；应降低结论强度并说明未知项。"),
        ("unknown", "答案未明确说明会影响判断的未知信息。"),
        ("reference", "引用资料不完整或无效；只列出实际支持结论的 reference 文档。"),
        ("next_steps", "缺少具体、可执行且安全的后续核查步骤。"),
        ("summary", "结论摘要缺失或不清楚；需直接说明现象与配置之间的关系。"),
    )
    result: list[str] = []
    for issue in issues:
        lowered = issue.casefold()
        matched = next((message for token, message in categories if token in lowered), None)
        if matched and matched not in result:
            result.append(matched)
        elif not matched and "must be" in lowered:
            result.append("答案结构或必填字段不完整；按技能规定返回完整 JSON。")
    return result


def update_skill(case: dict[str, Any], answer: dict[str, Any], hard_issues: list[str],
                 review_issues: list[str], files: list[Path], args: argparse.Namespace,
                 model: str | None) -> dict[str, Any]:
    current = ISSUE_ANALYSIS_SKILL.read_text(encoding="utf-8-sig")
    before = skill_digest(current)
    feedback = generalize_checker_issues(hard_issues) + review_issues
    payload = {
        "case": {"issue": case.get("issue"), "context": case.get("context", {})},
        "previous_answer": answer,
        "evaluation_feedback": feedback,
        "current_skill_markdown": current,
    }
    prompt = skill_prompt("skill_update", payload)
    raw, session, elapsed = run_opencode(
        executable=args.opencode, prompt=prompt, files=files, model=model,
        agent=args.agent, timeout=args.timeout, cwd=ROOT, label=f"{case['id']} skill_update",
    )
    result = parse_model_json(raw)
    updated = result.get("skill_markdown")
    if not isinstance(updated, str):
        raise ValueError("skill update output must contain string field skill_markdown")
    updated = validate_skill_markdown(updated)
    if updated == current:
        raise ValueError("skill update returned unchanged content")
    temporary = ISSUE_ANALYSIS_SKILL.with_suffix(".SKILL.md.tmp")
    temporary.write_text(updated, encoding="utf-8", newline="\n")
    temporary.replace(ISSUE_ANALYSIS_SKILL)
    after = skill_digest(updated)
    return {"session": session, "seconds": elapsed, "before_sha256": before,
            "after_sha256": after, "changed": before != after, "feedback": feedback}


def review_answer(case: dict[str, Any], answer: dict[str, Any], files: list[Path], args: argparse.Namespace,
                  model: str | None) -> tuple[dict[str, Any], str | None, float]:
    payload = {"case": {"id": case["id"], "issue": case.get("issue"), "context": case.get("context", {})}, "answer": answer}
    prompt = skill_prompt("review", payload)
    raw, session, elapsed = run_opencode(executable=args.opencode, prompt=prompt, files=files,
                                          model=model, agent=args.agent, timeout=args.timeout, cwd=ROOT,
                                          label=f"{case['id']} review")
    review = parse_model_json(raw)
    if not isinstance(review.get("passed"), bool) or not isinstance(review.get("issues", []), list):
        raise ValueError("review JSON must contain boolean passed and array issues")
    return review, session, elapsed


def fallback_answer(case_id: str, error: str) -> dict[str, Any]:
    return {"id": case_id, "decision": "", "summary": "生成失败：" + error[:500], "checks": [],
            "next_steps": [], "references": [], "unknowns": []}


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--trace", type=Path, default=DEFAULT_TRACE)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG, help="append human-readable run log")
    parser.add_argument("--verbose", action="store_true", help="print detailed exception tracebacks")
    parser.add_argument("--opencode", default=os.environ.get("OPENCODE", "opencode"))
    parser.add_argument("--model", default=os.environ.get("SMARTLOGGER_OPENCODE_MODEL"), help="OpenCode provider/model; omit to use configured default")
    parser.add_argument("--generator-model", default=os.environ.get("SMARTLOGGER_GENERATOR_MODEL"))
    parser.add_argument("--evaluator-model", default=os.environ.get("SMARTLOGGER_EVALUATOR_MODEL"))
    parser.add_argument("--skill-editor-model", "--repair-model", dest="repair_model",
                        default=os.environ.get("SMARTLOGGER_SKILL_EDITOR_MODEL") or os.environ.get("SMARTLOGGER_REPAIR_MODEL"),
                        metavar="MODEL", help="model used to improve issue_analysis/SKILL.md between evaluation rounds")
    parser.add_argument("--agent", help="optional configured OpenCode agent")
    parser.add_argument("--max-skill-updates", "--max-repairs", dest="max_repairs", type=int, default=2,
                        help="maximum SKILL.md improvement rounds; each round regenerates and reevaluates the answer")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--case-id", action="append", help="run selected case id(s); may be repeated")
    args = parser.parse_args()

    args.log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(args.log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    LOGGER.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    LOGGER.handlers.clear()
    LOGGER.addHandler(console)
    LOGGER.addHandler(file_handler)
    LOGGER.propagate = False

    executable = shutil.which(args.opencode) if not Path(args.opencode).is_file() else args.opencode
    if not executable:
        print(f"INPUT ERROR: cannot find OpenCode executable: {args.opencode}", file=sys.stderr)
        return 2
    # Prefer the npm package's native executable over its .cmd shim on Windows.
    # This avoids routing prompts through cmd.exe (where percent expansion can
    # alter case text) while keeping --opencode compatible with custom shims.
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        native = Path(executable).parent / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
        if native.is_file():
            executable = str(native)
    # All stages, including semantic review, must use the resolved executable.
    # review_answer receives args and reads args.opencode when starting its CLI.
    args.opencode = executable
    if args.max_repairs < 0 or args.timeout <= 0:
        print("INPUT ERROR: --max-repairs must be >= 0 and --timeout must be > 0", file=sys.stderr)
        return 2
    try:
        if not ISSUE_ANALYSIS_SKILL.is_file():
            raise ValueError(f"issue_analysis skill not found: {ISSUE_ANALYSIS_SKILL}")
        cases_by_id = index_rows(read_jsonl(args.cases), "cases")
        selected_ids = args.case_id or list(cases_by_id)
        missing = [case_id for case_id in selected_ids if case_id not in cases_by_id]
        if missing:
            raise ValueError("unknown case id(s): " + ", ".join(missing))
        cases = [cases_by_id[case_id] for case_id in selected_ids]
        all_references = sorted({reference for case in cases for reference in case.get("required_references", [])})
        files = []
        for reference in all_references:
            path = (ROOT / reference).resolve()
            if not path.is_relative_to(ROOT.resolve()) or not path.is_file():
                raise ValueError(f"reference missing or outside repository: {reference}")
            files.append(path)
    except (ValueError, OSError) as exc:
        print(f"INPUT ERROR: {exc}", file=sys.stderr)
        return 2

    outputs: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    overall_pass = True
    LOGGER.info("本次评估开始：cases=%d, max_repairs=%d, output=%s, trace=%s",
                len(cases), args.max_repairs, args.output, args.trace)
    for case in cases:
        case_id = case["id"]
        # OpenCode loads the project skill through @issue_analysis; only product
        # references are attached with --file.
        case_files = [(ROOT / ref).resolve() for ref in case.get("required_references", [])]
        attempt_records: list[dict[str, Any]] = []
        draft: dict[str, Any] | None = None
        passed = False
        last_error: str | None = None
        final_hard_issues: list[str] = []
        final_review_issues: list[str] = []
        LOGGER.info("========== %s 开始：%s（skill=@issue_analysis，reference 附件 %d 个）==========",
                    case_id, case.get("issue", "无问题描述"), len(case_files))
        for attempt in range(args.max_repairs + 1):
            stage = "generate"
            model = args.generator_model or args.model
            record: dict[str, Any] = {
                "attempt": attempt,
                "stage": stage,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "skill_sha256_before": skill_digest(ISSUE_ANALYSIS_SKILL.read_text(encoding="utf-8-sig")),
            }
            LOGGER.info("%s: 第 %d/%d 轮，阶段=生成答案", case_id, attempt + 1, args.max_repairs + 1)

            if attempt > 0:
                previous = attempt_records[-1]
                # Tool/CLI failures are not prompt defects; retrying by mutating the skill
                # would waste model calls and could corrupt otherwise useful instructions.
                if previous.get("error") or previous.get("review_error"):
                    LOGGER.error("%s: 上一轮模型调用失败，跳过技能修改和后续迭代；先处理日志中的调用错误", case_id)
                    break
                LOGGER.info("%s: 根据上一轮评估反馈改进 SKILL.md", case_id)
                try:
                    skill_update = update_skill(
                        case, draft or {}, previous.get("deterministic_issues", []),
                        previous.get("review_issues", []), case_files, args,
                        args.repair_model or args.model,
                    )
                    record["skill_update"] = skill_update
                    LOGGER.info("%s: SKILL.md 已更新（sha256 %s → %s）",
                                case_id, skill_update["before_sha256"][:12], skill_update["after_sha256"][:12])
                except Exception as exc:
                    record["skill_update_error"] = str(exc)
                    record["passed"] = False
                    record["finished_at"] = datetime.now(timezone.utc).isoformat()
                    attempt_records.append(record)
                    last_error = str(exc)
                    LOGGER.error("%s: SKILL.md 修改失败：%s", case_id, exc, exc_info=args.verbose)
                    break
            try:
                payload: dict[str, Any] = {
                    "case": {"id": case["id"], "issue": case.get("issue"), "context": case.get("context", {})}
                }
                prompt = skill_prompt("generate", payload)
                raw, session, elapsed = run_opencode(executable=executable, prompt=prompt, files=case_files,
                                                      model=model, agent=args.agent, timeout=args.timeout, cwd=ROOT,
                                                      label=f"{case_id} generate")
                try:
                    candidate = parse_model_json(raw)
                except Exception as exc:
                    record.update({"raw_output_tail": raw[-3000:], "parse_error": str(exc)})
                    raise ValueError(f"model output JSON parse failed: {exc}; output tail={raw[-1000:]}") from exc
                draft = candidate
                draft["id"] = case_id
                record.update({"generation_session": session, "generation_seconds": elapsed})
                hard_issues = check_case(case, draft)
                final_hard_issues = hard_issues
                LOGGER.info("%s: 确定性检查 %s（%d 项问题）", case_id,
                            "通过" if not hard_issues else "未通过", len(hard_issues))
                for issue in hard_issues:
                    LOGGER.warning("%s: 条件检查失败：%s", case_id, issue)
                judge_issues: list[str] = []
                try:
                    review, review_session, review_seconds = review_answer(
                        case, draft, case_files, args, args.evaluator_model or args.model)
                    record.update({"review": review, "review_session": review_session, "review_seconds": review_seconds})
                    judge_issues = [str(x) for x in review.get("issues", [])]
                    if not review["passed"] and not judge_issues:
                        judge_issues = ["semantic review did not pass; provide a specific evidence-based correction"]
                    LOGGER.info("%s: 语义审查 %s（%d 项问题）", case_id,
                                "通过" if review["passed"] and not judge_issues else "未通过", len(judge_issues))
                    for issue in judge_issues:
                        LOGGER.warning("%s: 语义审查问题：%s", case_id, issue)
                except Exception as exc:
                    judge_issues = [f"semantic review failed: {exc}"]
                    record["review_error"] = str(exc)
                    LOGGER.error("%s: 语义审查调用或解析失败：%s", case_id, exc, exc_info=args.verbose)
                final_review_issues = judge_issues
                record["deterministic_issues"] = hard_issues
                record["review_issues"] = judge_issues
                passed = not hard_issues and not judge_issues
                record["passed"] = passed
                record["skill_sha256_after"] = skill_digest(ISSUE_ANALYSIS_SKILL.read_text(encoding="utf-8-sig"))
                if not passed and attempt < args.max_repairs and not record.get("review_error"):
                    LOGGER.warning("%s: 本轮未通过；下一轮将先修改 SKILL.md，再重新生成答案", case_id)
                last_error = None
            except Exception as exc:
                record["error"] = str(exc)
                record["passed"] = False
                last_error = str(exc)
                passed = False
                LOGGER.error("%s: %s 阶段失败：%s", case_id, stage, exc, exc_info=args.verbose)
            record["finished_at"] = datetime.now(timezone.utc).isoformat()
            attempt_records.append(record)
            if passed:
                break
        if draft is None:
            draft = fallback_answer(case_id, last_error or "no answer generated")
            final_hard_issues = check_case(case, draft)
        # Re-evaluate final answer locally; semantic review status remains in trace.
        # If a later generation failed, retain the previous answer and its
        # evaluation status rather than accidentally marking it passed.
        passed = not final_hard_issues and not final_review_issues
        draft["evaluation"] = {"passed": passed, "deterministic_issues": final_hard_issues, "review_issues": final_review_issues}
        outputs.append(draft)
        traces.append({"id": case_id, "passed": passed, "attempts": attempt_records})
        overall_pass = overall_pass and passed
        write_jsonl(args.output, outputs)
        write_jsonl(args.trace, traces)
        LOGGER.info("[%s] %s（%d attempt(s)）", "PASS" if passed else "FAIL", case_id, len(attempt_records))
    LOGGER.info("评估结束：%d/%d passed；输出=%s；trace=%s；日志=%s",
                sum(bool(row["evaluation"]["passed"]) for row in outputs), len(outputs),
                args.output, args.trace, args.log_file)
    return 0 if overall_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())

