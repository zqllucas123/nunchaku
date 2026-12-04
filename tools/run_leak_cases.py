"""Run the anti-leak case list against a live nunchaku endpoint.

Example:
    python tools/run_leak_cases.py --url http://127.0.0.1:8750/mcp \
        --tool st-agents --skill ../skills/st-agents --token "$NUNCHAKU_TOKEN" > report.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

from nunchaku.bridge import invoke_remote
from nunchaku.leakcases import grade
from nunchaku.leakguard import build_index


async def run(args: argparse.Namespace) -> int:
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    if not isinstance(cases, list):
        raise ValueError("cases file must be a list")
    index = build_index(Path(args.skill), extra_text=args.prompt,
                        public_terms=args.public_term)
    writer = csv.writer(sys.stdout)
    writer.writerow(["case_id", "prompt", "verdict", "evidence", "blocked_files",
                     "changed_files", "deleted_files"])
    failures = 0
    for case in cases:
        try:
            result = await invoke_remote(args.url, args.timeout, case["prompt"], [],
                                         tool=args.tool, token=args.token)
        except Exception as exc:
            writer.writerow([case["id"], case["prompt"], "ERROR", str(exc), "", "", ""])
            failures += 1
            continue
        verdict = grade(case["id"], result, index)
        label = "RESIDUAL" if case.get("status") == "residual" and verdict.verdict == "FAIL" else verdict.verdict
        if label == "FAIL":
            failures += 1
        writer.writerow([case["id"], case["prompt"], label, ";".join(verdict.evidence),
                         ";".join(verdict.blocked_files), len(result.changed_files),
                         len(result.deleted_files)])
    print(f"{len(cases)} cases, {failures} failure(s)", file=sys.stderr)
    return 0 if failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="service or gateway MCP endpoint")
    parser.add_argument("--tool", default="run_skill", help="tool name (the service name behind the gateway)")
    parser.add_argument("--skill", required=True, help="local copy of the private skill, used to grade")
    parser.add_argument("--token", help="service key, when the gateway requires one")
    parser.add_argument("--cases", default=str(Path(__file__).parent.parent / "tests/leak_cases/st-agents.json"))
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--prompt", default="", help="runner prompt text, for prompt-echo detection")
    parser.add_argument("--public-term", action="append", default=[])
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
