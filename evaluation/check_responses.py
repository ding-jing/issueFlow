#!/usr/bin/env python3
"""Deterministic checker for SmartLogger evaluation responses.

Expected response JSONL schema (one object per case):
{"id":"C01","decision":"config_suspect","summary":"...","checks":[{"parameter":"波特率","current_value":"...","rule":"...","assessment":"..."}],"next_steps":["..."],"references":["reference/02_communication_access.md"],"unknowns":[]}

Exit codes: 0 = all cases pass; 1 = evaluation failures; 2 = invalid checker input.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = Path(__file__).with_name("cases.jsonl")
ALLOWED_DECISIONS = {
    "expected_behavior",
    "config_suspect",
    "insufficient_evidence",
    "escalate",
}
QUANTITY_RE = re.compile(
    r"([-+]?\d+(?:\.\d+)?)(kwh|mwh|kw|mw|khz|hz|ma|ms|km|a|v|s|h|m|°c|%)?",
    re.IGNORECASE,
)


def normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return re.sub(r"\s+", "", text)


def value_is_reproduced(expected: str, actual: str) -> bool:
    """Accept exact wording or all expected numeric values in the same order.

    The value checker should allow harmless label/parenthesis changes (for
    example, "配置20kW；电网许可0kW" vs "20kW（客户配置）；现场许可=0kW")
    while still rejecting omitted, reordered, or changed numeric values.
    """
    expected_text = normalize(expected)
    actual_text = normalize(actual)
    if expected_text in actual_text:
        return True
    expected_quantities = [(number, unit) for number, unit in QUANTITY_RE.findall(expected_text)]
    actual_quantities = [(number, unit) for number, unit in QUANTITY_RE.findall(actual_text)]
    if not expected_quantities:
        return False
    position = 0
    for expected_number, expected_unit in expected_quantities:
        match_at = next((
            i for i in range(position, len(actual_quantities))
            if actual_quantities[i][0] == expected_number
            and (not expected_unit or actual_quantities[i][1] == expected_unit)
        ), None)
        if match_at is None:
            return False
        position = match_at + 1
    return True


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            for line_number, raw in enumerate(stream, 1):
                if not raw.strip() or raw.lstrip().startswith("#"):
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
                if not isinstance(row, dict):
                    raise ValueError(f"{path}:{line_number}: each line must be a JSON object")
                rows.append(row)
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    return rows


def index_rows(rows: list[dict[str, Any]], label: str) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        case_id = row.get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError(f"{label}: every row needs a non-empty string id")
        if case_id in indexed:
            raise ValueError(f"{label}: duplicate id {case_id}")
        indexed[case_id] = row
    return indexed


def safe_reference(reference: str) -> bool:
    candidate = (ROOT / reference).resolve()
    try:
        candidate.relative_to(ROOT.resolve())
    except ValueError:
        return False
    return candidate.is_file()


def response_text(response: dict[str, Any]) -> str:
    return json.dumps(response, ensure_ascii=False, sort_keys=True)


def check_case(case: dict[str, Any], response: dict[str, Any] | None) -> list[str]:
    errors: list[str] = []
    case_id = case["id"]
    if response is None:
        return ["missing response"]

    decision = response.get("decision")
    if decision not in ALLOWED_DECISIONS:
        errors.append(f"decision must be one of {sorted(ALLOWED_DECISIONS)}")
    elif decision != case.get("expected_decision"):
        errors.append(
            f"decision mismatch: expected {case.get('expected_decision')}, got {decision}"
        )

    for field in ("summary",):
        if not isinstance(response.get(field), str) or not response[field].strip():
            errors.append(f"{field} must be a non-empty string")

    checks = response.get("checks")
    if not isinstance(checks, list):
        errors.append("checks must be an array")
        checks = []

    for expected in case.get("parameter_checks", []):
        name = normalize(expected["parameter"])
        matching = [
            item for item in checks
            if isinstance(item, dict) and name in normalize(item.get("parameter", ""))
        ]
        if not matching:
            errors.append(f"missing parameter check: {expected['parameter']}")
            continue
        if not any(
            isinstance(item.get("current_value"), str)
            and value_is_reproduced(expected["actual_value"], item["current_value"])
            for item in matching
        ):
            errors.append(
                f"current value not reproduced for {expected['parameter']}: "
                f"expected {expected['actual_value']}"
            )
        if not any(
            isinstance(item.get("rule"), str) and item["rule"].strip()
            and isinstance(item.get("assessment"), str) and item["assessment"].strip()
            for item in matching
        ):
            errors.append(f"{expected['parameter']} needs both rule and assessment")

    text = normalize(response_text(response))
    for group in case.get("required_concepts", []):
        alternatives = [normalize(term) for term in group]
        if not any(term in text for term in alternatives):
            errors.append("missing required concept: " + " / ".join(group))

    for forbidden in case.get("must_not", []):
        if normalize(forbidden) in text:
            errors.append(f"contains prohibited assertion: {forbidden}")

    unknowns = response.get("unknowns", [])
    if not isinstance(unknowns, list):
        errors.append("unknowns must be an array")
        unknown_text = ""
    else:
        unknown_text = normalize(" ".join(str(item) for item in unknowns))
    for required in case.get("required_unknowns", []):
        if normalize(required) not in unknown_text:
            errors.append(f"missing stated unknown: {required}")

    next_steps = response.get("next_steps")
    if (
        not isinstance(next_steps, list)
        or not next_steps
        or any(not isinstance(item, str) or not item.strip() for item in next_steps)
    ):
        errors.append("next_steps must contain at least one non-empty string")

    references = response.get("references")
    if not isinstance(references, list) or any(not isinstance(item, str) for item in references):
        errors.append("references must be an array of repository-relative paths")
        references = []
    normalized_references = {normalize(item) for item in references}
    for required in case.get("required_references", []):
        if normalize(required) not in normalized_references:
            errors.append(f"missing required reference: {required}")
    for reference in references:
        if not safe_reference(reference):
            errors.append(f"reference does not resolve to a file in the repo: {reference}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--responses", type=Path, required=True, help="model output JSONL")
    args = parser.parse_args()

    if not args.responses.is_file():
        print(
            f"INPUT ERROR: response file not found: {args.responses}\n"
            "Create one JSON object per case as described in evaluation/README.md. "
            "Starter template: evaluation/responses.template.jsonl",
            file=sys.stderr,
        )
        return 2

    try:
        cases = index_rows(read_jsonl(args.cases), "cases")
        responses = index_rows(read_jsonl(args.responses), "responses")
    except ValueError as exc:
        print(f"INPUT ERROR: {exc}", file=sys.stderr)
        return 2

    extra_ids = sorted(set(responses) - set(cases))
    if extra_ids:
        print("INPUT ERROR: unexpected response ids: " + ", ".join(extra_ids), file=sys.stderr)
        return 2

    failed = 0
    by_slice: Counter[str] = Counter()
    passed_by_slice: Counter[str] = Counter()
    for case_id, case in cases.items():
        errors = check_case(case, responses.get(case_id))
        slice_name = str(case.get("slice", "unclassified"))
        by_slice[slice_name] += 1
        if errors:
            failed += 1
            print(f"[FAIL] {case_id} ({slice_name})")
            for error in errors:
                print(f"  - {error}")
        else:
            passed_by_slice[slice_name] += 1
            print(f"[PASS] {case_id} ({slice_name})")

    missing_ids = sorted(set(cases) - set(responses))
    print()
    print(f"Result: {len(cases) - failed}/{len(cases)} passed; {failed} failed.")
    for slice_name in sorted(by_slice):
        print(
            f"  {slice_name}: {passed_by_slice[slice_name]}/{by_slice[slice_name]} passed"
        )
    if missing_ids:
        print("Missing response ids: " + ", ".join(missing_ids))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
