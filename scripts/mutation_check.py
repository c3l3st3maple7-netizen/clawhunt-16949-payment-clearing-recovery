#!/usr/bin/env python3
"""Mutation testing for #16949: apply semantic mutants to the reference module and require every one to be killed.

Writes docs/mutation_report.json with per-mutant label, module, description, status and failing tests.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[1]
MODULE = "app/clearing_recovery.py"
MUTANTS = [
    {
        "label": "stuck_boundary_strict",
        "description": "diagnose STUCK_SUBMITTED excludes the exact stuck_timeout_sec boundary (> instead of >=)",
        "old": '        if status == "SUBMITTED" and age >= float(stuck_timeout_sec):',
        "new": '        if status == "SUBMITTED" and age > float(stuck_timeout_sec):',
    },
    {
        "label": "dead_letter_off_by_one",
        "description": "recover dead-letters only when attempts exceed max_attempts instead of reaching it",
        "old": "                if new_attempts >= max_attempts:",
        "new": "                if new_attempts > max_attempts:",
    },
    {
        "label": "backoff_linear",
        "description": "requeue delay grows linearly (2 * attempts) instead of exponentially (2 ** attempts)",
        "old": "                    delay = min(2.0 ** new_attempts, BACKOFF_CAP_SEC)",
        "new": "                    delay = min(2.0 * new_attempts, BACKOFF_CAP_SEC)",
    },
    {
        "label": "backoff_uncapped",
        "description": "requeue delay ignores the 60 second BACKOFF_CAP_SEC cap",
        "old": "                    delay = min(2.0 ** new_attempts, BACKOFF_CAP_SEC)",
        "new": "                    delay = 2.0 ** new_attempts",
    },
    {
        "label": "duplicate_keep_latest",
        "description": "duplicate cleanup voids the earliest settlement and keeps the latest instead",
        "old": "                for sid, _, _ in active[1:]:",
        "new": "                for sid, _, _ in active[:-1]:",
    },
    {
        "label": "orphan_status_void",
        "description": "ORPHAN_SETTLEMENT marks orphan settlements VOID instead of REJECTED",
        "old": "                    conn.execute(\"UPDATE settlements SET status = 'REJECTED' WHERE settlement_id = ?\", (sid,))",
        "new": "                    conn.execute(\"UPDATE settlements SET status = 'VOID' WHERE settlement_id = ?\", (sid,))",
    },
    {
        "label": "missing_settlement_pk_order",
        "description": "deterministic settlement key is stl-{batch_id}-{payment_id} instead of stl-{payment_id}-{batch_id}",
        "old": '                sid = f"stl-{pid}-{batch_id}"',
        "new": '                sid = f"stl-{batch_id}-{pid}"',
    },
    {
        "label": "mismatch_sets_captured",
        "description": "AMOUNT_MISMATCH leaves the payment CAPTURED instead of moving it to DISPUTED",
        "old": "                conn.execute(\"UPDATE payments SET status = 'DISPUTED', updated_at = ? WHERE payment_id = ?\",",
        "new": "                conn.execute(\"UPDATE payments SET status = 'CAPTURED', updated_at = ? WHERE payment_id = ?\",",
    },
    {
        "label": "mismatch_ignores_disputed_status",
        "description": "diagnose keeps reporting AMOUNT_MISMATCH for payments already in DISPUTED status",
        "old": '            if status != "DISPUTED" and any(s_amount != amount_cents for _, s_amount, _ in remaining):',
        "new": "            if any(s_amount != amount_cents for _, s_amount, _ in remaining):",
    },
    {
        "label": "cursor_regression_allowed",
        "description": "advance_checkpoint accepts a cursor smaller than the stored cursor",
        "old": "    if current is not None and cursor < current:",
        "new": "    if False:",
    },
    {
        "label": "resume_cursor_inclusive",
        "description": "resume uses payment_id >= cursor so consecutive pages overlap",
        "old": '        "FROM payments WHERE batch_id = ? AND payment_id > ? ORDER BY payment_id LIMIT ?",',
        "new": '        "FROM payments WHERE batch_id = ? AND payment_id >= ? ORDER BY payment_id LIMIT ?",',
    },
    {
        "label": "resume_no_checkpoint_advance",
        "description": "resume returns the page but never advances the checkpoint cursor",
        "old": "    if out:\n        advance_checkpoint(conn, batch_id, out[-1].payment_id, now)",
        "new": "    if False:\n        advance_checkpoint(conn, batch_id, out[-1].payment_id, now)",
    },
    {
        "label": "stuck_attempts_not_incremented",
        "description": "STUCK_SUBMITTED recovery does not increment the attempts counter",
        "old": "                new_attempts = attempts + 1",
        "new": "                new_attempts = attempts",
    },
    {
        "label": "invalid_limit_zero_allowed",
        "description": "resume accepts limit=0 instead of raising InvalidArgument",
        "old": "    if not _is_positive_int(limit):",
        "new": "    if not _is_positive_int(limit) and limit != 0:",
    },
    {
        "label": "reconcile_captured_excludes_settled",
        "description": "reconcile captured_cents omits SETTLED payments",
        "old": "        \"AND status IN ('CAPTURED', 'SETTLED')\", (batch_id,)).fetchone()[0])",
        "new": "        \"AND status IN ('CAPTURED')\", (batch_id,)).fetchone()[0])",
    },
]

_FAILED = re.compile(r"FAILED (tests/[^\s:]+::[^\s]+)")


def main() -> int:
    workdir = Path(sys.argv[1]).resolve()
    source = (workdir / MODULE).read_text(encoding="utf-8")
    results: list[dict[str, object]] = []
    for mutant in MUTANTS:
        label = str(mutant["label"])
        old = str(mutant["old"])
        new = str(mutant["new"])
        if old not in source:
            results.append({"label": label, "module": MODULE, "description": mutant["description"],
                            "status": "invalid", "reason": "pattern not found"})
            continue
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "work"
            shutil.copytree(workdir, copy)
            (copy / MODULE).write_text(source.replace(old, new, 1), encoding="utf-8")
            env = dict(os.environ)
            env["HARBOR_WORKDIR"] = str(copy)
            env["HARBOR_GATE_RUN"] = "1"
            env["HARBOR_MUTATION_RUN"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "tests/test_outputs.py", "-q", "-p", "no:cacheprovider"],
                cwd=TASK_ROOT, env=env, capture_output=True, text=True,
            )
            killed = proc.returncode != 0
            failed = sorted(set(_FAILED.findall(proc.stdout + proc.stderr)))[:6]
            results.append({
                "label": label,
                "module": MODULE,
                "description": mutant["description"],
                "status": "killed" if killed else "survived",
                "returncode": proc.returncode,
                "failed_tests": failed,
            })
    total = len(MUTANTS)
    killed_count = sum(1 for r in results if r["status"] == "killed")
    report = {
        "task_id": "16949",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "mutants": total,
        "killed": killed_count,
        "kill_rate": round(killed_count / total, 3),
        "results": results,
    }
    out = TASK_ROOT / "docs" / "mutation_report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if killed_count == total else 1


if __name__ == "__main__":
    sys.exit(main())
