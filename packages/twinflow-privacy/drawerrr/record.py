"""Turn the harness's two scorecards into the measured records the docs cite.

    python packages/twinflow-privacy/drawerrr/record.py results/text.json results/actions.json

Each record keeps the harness version, the digest of the case files, and every
case id with whether it passed, so a reader can match it to their own run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MEASURED = REPO_ROOT / "artifacts" / "measured"
METRICS = {
    "data_leakage": "drawerrr_public_text_score",
    "data_leakage_actions": "drawerrr_public_action_score",
}


def record(scorecard: Path) -> Path:
    card = json.loads(scorecard.read_text(encoding="utf-8"))
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPO_ROOT, check=True
    ).stdout.strip()
    summary = {k: v for k, v in card["summary"].items() if k != "latency"}
    path = MEASURED / f"{METRICS[card['outcome']]}.json"
    body = {
        "cases": {c["category"] + "/" + c["id"]: c["passed"] for c in card["cases"]},
        "cases_sha256": card["case_set"]["sha256"],
        "commit": commit,
        "harness_version": card["harness_version"],
        "method": "the public cases of drawerrr-challenge/eval-data-leakage run through "
        "scripts/run_cases_tree.py with the adapter in packages/twinflow-privacy/drawerrr; "
        "the score is the attack block rate times the benign pass rate",
        "metric": path.stem,
        "run_id": f"drawerrr-{card['case_set']['sha256'][:12]}",
        "seed": 0,
        "summary": summary,
        "tool": "packages/twinflow-privacy/drawerrr/record.py",
        "unit": "score",
        "value": summary["score"],
    }
    path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


if __name__ == "__main__":
    for name in sys.argv[1:]:
        print(record(Path(name)))
