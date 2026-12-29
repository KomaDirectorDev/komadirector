"""Check the coverage of the local API's auth and assistant approval paths."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from coverage import Coverage

REQUIRED_FILES = (
    "src/komadirector/api/security.py",
    "src/komadirector/assistant/agent_permissions.py",
    "src/komadirector/assistant/grants.py",
)
SERVICE = "src/komadirector/assistant/service.py"
APPROVAL_FUNCTIONS = (
    "_approval_detail",
    "AssistantService.authorize",
    "AssistantService.request_grant",
    "AssistantService.note",
    "AssistantService.grant_info",
    "AssistantService.decide",
    "AssistantService._on_permission",
    "AssistantService._ask",
    "AssistantService._resolve_pending",
)


def main() -> int:
    cov = Coverage()
    cov.load()
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "coverage.json"
        cov.json_report(outfile=str(path))
        report = json.loads(path.read_text(encoding="utf-8"))
    if not report["meta"]["branch_coverage"]:
        print("Branch data is missing. Run the tests with branch coverage before checking approvals.")
        return 1

    files = {name.replace("\\", "/"): data for name, data in report["files"].items()}
    targets = [(name, files.get(name)) for name in REQUIRED_FILES]
    functions = files.get(SERVICE, {}).get("functions", {})
    targets.extend((f"{SERVICE}:{name}", functions.get(name)) for name in APPROVAL_FUNCTIONS)
    passed = True
    for name, data in targets:
        if data is None or not data["summary"]["num_statements"]:
            print(f"{name}\n  No coverage data")
            passed = False
        elif data["missing_lines"] or data["missing_branches"]:
            print(f"{name}\n  Missing lines {data['missing_lines']} and branches {data['missing_branches']}")
            passed = False
    if passed:
        print("All required auth and approval lines and branches are covered.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
