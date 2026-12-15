"""Produce an upload copy without accepted in-source Opengrep suppressions."""
import json
import sys
from pathlib import Path


def write_github_report(source: Path, destination: Path) -> int:
    if source.resolve() == destination.resolve():
        raise ValueError("Keep the audit SARIF and the GitHub copy separate.")
    report = json.loads(source.read_text(encoding="utf-8"))
    if not report["runs"]:
        raise ValueError("Expected at least one completed scan run.")
    removed = 0
    for run in report["runs"]:
        results = run.get("results", [])
        kept = [
            result for result in results
            if not any(
                entry.get("kind") == "inSource" and entry.get("status", "accepted") == "accepted"
                for entry in result.get("suppressions", [])
            )
        ]
        removed += len(results) - len(kept)
        run["results"] = kept
    destination.write_text(json.dumps(report, ensure_ascii=False) + "\n", encoding="utf-8")
    return removed


if __name__ == "__main__":
    source, destination = map(Path, sys.argv[1:])
    print(f"Excluded {write_github_report(source, destination)} accepted in-source suppressions from GitHub upload.")
