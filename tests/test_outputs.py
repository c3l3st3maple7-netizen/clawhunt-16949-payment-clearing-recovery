"""Grading tests for Harbor task #16949 (支付清结算 · 故障诊断与恢复)."""
from __future__ import annotations

import ast
import importlib
import json
import os
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

TASK_ROOT = Path(__file__).resolve().parents[1]
WORKDIR = Path(os.environ.get("HARBOR_WORKDIR", TASK_ROOT / "solution")).resolve()
if str(WORKDIR) not in sys.path:
    sys.path.insert(0, str(WORKDIR))

cs: Any = importlib.import_module("app.clearing_recovery")

B = "batch-001"
B2 = "batch-002"

REQUIRED_FILES = (
    "task.yaml", "instruction.md", "milestones.json", "README.md", "pyproject.toml", "LICENSE",
    "starter/app/__init__.py", "starter/app/clearing_recovery.py",
    "solution/solve.sh", "solution/app/__init__.py", "solution/app/clearing_recovery.py",
    "tests/test_outputs.py", "scripts/run.sh", "scripts/validate_structure.py",
    "scripts/mutation_check.py", "scripts/run_milestones.py",
    "environment/README.md", "environment/requirements-dev.txt", "environment/check_env.py",
    "docs/SOURCES.md", "docs/PROVENANCE.md", "docs/audit_record.json", "docs/mutation_report.json",
    "docs/run-telemetry.jsonl", "docs/test-results.txt", "docs/dag.md",
    "docs/model-trial.md", "docs/anti-cheat-audit.md",
    ".github/workflows/ci.yml", ".gitignore",
)
TELEMETRY_FIELDS = ("milestone_id", "timestamp", "started_at", "finished_at",
                    "wait_ms", "tokens_in", "tokens_out", "agent_turns")
PUBLIC_SYMBOLS = (
    "STUCK_TIMEOUT_SEC", "MAX_ATTEMPTS", "BACKOFF_CAP_SEC", "PAYMENT_STATUSES",
    "ACTIVE_SETTLEMENT_STATUSES", "SETTLEMENT_STATUSES",
    "Issue", "RecoveryReport", "Payment",
    "UnknownBatch", "CheckpointRegression", "InvalidArgument",
    "init_db", "insert_payment", "insert_settlement", "diagnose", "recover",
    "get_checkpoint", "advance_checkpoint", "resume", "reconcile",
)
FORBIDDEN_IMPORTS = {"socket", "urllib", "http", "requests", "httpx", "ftplib", "smtplib"}
NON_DETERMINISTIC_IMPORTS = {"time", "datetime", "random", "secrets", "uuid"}
GATE_RUN = os.environ.get("HARBOR_GATE_RUN") == "1"
BOOTSTRAP = os.environ.get("HARBOR_TELEMETRY_BOOTSTRAP") == "1"
MUTATION_RUN = os.environ.get("HARBOR_MUTATION_RUN") == "1"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("network is disabled for this Harbor task")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)


def _fresh() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    cs.init_db(conn)
    return conn


def _pay(conn: sqlite3.Connection, pid: str, amount: int, status: str, updated_at: float,
         attempts: int = 0, batch: str = B) -> None:
    cs.insert_payment(conn, pid, batch, "m-1", amount, status, updated_at, attempts=attempts)


def _active(conn: sqlite3.Connection, pid: str, batch: str = B) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT settlement_id, status FROM settlements WHERE batch_id = ? AND payment_id = ? "
        "AND status IN ('PENDING', 'SETTLED') ORDER BY settlement_id", (batch, pid)).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _logs(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT payment_id, action, code FROM recovery_log ORDER BY id").fetchall()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


# -- package-level checks (AC1 / AC3 / AC4 / AC5 / AC6) ----------------------
def test_task_yaml_and_layout() -> None:
    meta = yaml.safe_load((TASK_ROOT / "task.yaml").read_text(encoding="utf-8"))
    assert meta["format"] == "harbor"
    assert str(meta["id"]) == "16949"
    for rel in REQUIRED_FILES:
        if (GATE_RUN or BOOTSTRAP) and rel in ("docs/test-results.txt", "docs/mutation_report.json",
                                               "docs/run-telemetry.jsonl"):
            continue
        assert (TASK_ROOT / rel).exists(), rel
    assert (os.stat(TASK_ROOT / "scripts" / "run.sh").st_mode & 0o777) == 0o755
    assert os.access(TASK_ROOT / "solution" / "solve.sh", os.X_OK)
    assert len((TASK_ROOT / "instruction.md").read_text(encoding="utf-8")) >= 300
    assert (TASK_ROOT / "environment" / "README.md").read_text(encoding="utf-8").strip()


def test_milestones_dag() -> None:
    ms = json.loads((TASK_ROOT / "milestones.json").read_text(encoding="utf-8"))
    nodes = {n["id"]: n for n in ms["milestones"]}
    assert len(nodes) >= 5
    assert {"M1", "M6"} <= set(nodes)
    for node in nodes.values():
        assert node["checkpoint"] and node["check"]
        assert all(dep in nodes for dep in node["depends_on"])
    derived_edges = {(dep, k) for k, v in nodes.items() for dep in v["depends_on"]}
    explicit_edges = {(e["from"], e["to"]) for e in ms["edges"]}
    assert explicit_edges == derived_edges, "edges must match depends_on"
    indeg = {k: len(v["depends_on"]) for k, v in nodes.items()}
    children: dict[str, list[str]] = {k: [] for k in nodes}
    for k, v in nodes.items():
        for dep in v["depends_on"]:
            children[dep].append(k)
    stack = [k for k, d in indeg.items() if d == 0]
    visited = 0
    while stack:
        cur = stack.pop()
        visited += 1
        for nxt in children[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                stack.append(nxt)
    assert visited == len(nodes)
    fields = " ".join(ms["telemetry"]["fields"]).lower()
    for need in ("milestone_id", "timestamp", "started_at", "finished_at", "wait_ms", "token"):
        assert need in fields, need
    assert ms["telemetry"]["log_path"] == "docs/run-telemetry.jsonl"


def test_telemetry_records() -> None:
    ms = json.loads((TASK_ROOT / "milestones.json").read_text(encoding="utf-8"))
    telemetry_path = TASK_ROOT / "docs" / "run-telemetry.jsonl"
    if (GATE_RUN or BOOTSTRAP) and not telemetry_path.exists():
        return
    lines = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    ids = {m["id"] for m in ms["milestones"]}
    if not GATE_RUN and not BOOTSTRAP:
        assert len(lines) == len(ids)
        assert {row["milestone_id"] for row in lines} == ids
    for row in lines:
        for field in TELEMETRY_FIELDS:
            assert field in row, field
        for field in ("tokens_in", "tokens_out", "agent_turns"):
            assert isinstance(row[field], int) and row[field] >= 0
        assert isinstance(row["wait_ms"], int) and row["wait_ms"] >= 0
        assert datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00"))
        assert datetime.fromisoformat(str(row["finished_at"]).replace("Z", "+00:00"))
        assert datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
        assert isinstance(row.get("exit_code"), int)


def test_mutation_report() -> None:
    if MUTATION_RUN:
        # Inside a mutation subprocess the on-disk report describes the previous run; the mutant
        # must be killed by behavioural tests, never by a stale report.
        return
    report = json.loads((TASK_ROOT / "docs" / "mutation_report.json").read_text(encoding="utf-8"))
    assert report["mutants"] >= 6
    assert report["killed"] == report["mutants"] and report["kill_rate"] == 1.0
    assert all(r["status"] == "killed" for r in report["results"])
    assert len({r["label"] for r in report["results"]}) == report["mutants"]
    assert all(r.get("description") and r.get("module") for r in report["results"])
    assert all(r.get("failed_tests") for r in report["results"])
    assert report.get("python", "").startswith("3.12")


def test_audit_record_schema() -> None:
    audit = json.loads((TASK_ROOT / "docs" / "audit_record.json").read_text(encoding="utf-8"))
    assert audit["task_id"] == "16949"
    trial = audit["model_trial"]
    assert trial["status"] == "completed"
    assert trial["result"] == "passed"
    assert trial["run_at"]
    assert trial["duration_sec"] > 0
    assert trial["tokens_in"] > 0 and trial["tokens_out"] > 0
    assert "passed" in trial["pytest"]
    assert trial.get("notes")
    anti = audit["anti_cheat"]
    assert anti["status"] == "passed"
    assert len(anti["checks"]) >= 5
    assert all(c["result"] == "pass" and c["method"] for c in anti["checks"])


def test_sources_license() -> None:
    text = (TASK_ROOT / "docs" / "SOURCES.md").read_text(encoding="utf-8")
    for kw in ("原创", "AI 训练", "授权", "许可", "不含任何真实生产数据"):
        assert kw in text, kw
    lic = (TASK_ROOT / "LICENSE").read_text(encoding="utf-8")
    for kw in ("AI", "training", "evaluation", "modify", "redistribute"):
        assert kw.lower() in lic.lower(), kw
    prov = (TASK_ROOT / "docs" / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "16949" in prov and "原创" in prov


def test_instruction_documents_public_api() -> None:
    text = (TASK_ROOT / "instruction.md").read_text(encoding="utf-8")
    for sym in PUBLIC_SYMBOLS:
        assert sym in text, sym
    for phrase in ("Python 3.12", "HARBOR_WORKDIR", "SQLite", "sqlite3", "InvalidArgument",
                   "VOID_DUPLICATE", "DEAD_LETTER", "CREATE_SETTLEMENT", "REJECT_ORPHAN", "DISPUTE",
                   "参数化"):
        assert phrase in text, phrase


def test_environment_manifest() -> None:
    readme = (TASK_ROOT / "environment" / "README.md").read_text(encoding="utf-8")
    req = (TASK_ROOT / "environment" / "requirements-dev.txt").read_text(encoding="utf-8")
    for kw in ("3.12", "无网络", "no network"):
        assert kw in readme, kw
    for pkg in ("pytest", "ruff", "mypy", "PyYAML"):
        assert pkg.lower() in req.lower(), pkg
    ci = (TASK_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "scripts/run.sh" in ci and "3.12" in ci and "run_milestones.py" in ci


def test_no_network_dependencies() -> None:
    modules = [p for p in (WORKDIR / "app").glob("*.py") if p.name != "__init__.py"]
    assert len(modules) >= 1
    for mod in modules:
        imports = _imports(mod)
        assert not imports & FORBIDDEN_IMPORTS, mod.name
        assert not imports & NON_DETERMINISTIC_IMPORTS, mod.name
        text = mod.read_text(encoding="utf-8")
        assert "tests" not in text, mod.name
        assert "HARBOR_WORKDIR" not in text, mod.name


def test_starter_is_stub() -> None:
    stub = (TASK_ROOT / "starter" / "app" / "clearing_recovery.py").read_text(encoding="utf-8")
    assert "NotImplementedError" in stub and len(stub) < 300
    for sym in ("def init_db", "def diagnose", "def recover", "class RecoveryReport"):
        assert sym not in stub


def test_test_results_artifact() -> None:
    if GATE_RUN or BOOTSTRAP:
        return
    text = (TASK_ROOT / "docs" / "test-results.txt").read_text(encoding="utf-8")
    assert "ALL GATES PASSED" in text
    assert "passed" in text
    assert "/workspace" not in text and "bounty-work" not in text
    assert "FAIL:" not in text


# -- diagnosis ---------------------------------------------------------------
def test_diagnose_stuck_submitted_boundary() -> None:
    conn = _fresh()
    _pay(conn, "p1", 5000, "SUBMITTED", 1000.0)
    assert cs.diagnose(conn, B, 1599.0) == []
    issues = cs.diagnose(conn, B, 1600.0)
    assert [(i.code, i.payment_id) for i in issues] == [("STUCK_SUBMITTED", "p1")]
    assert cs.diagnose(conn, B, 1600.0, stuck_timeout_sec=700.0) == []
    assert cs.diagnose(conn, B, 1600.0, stuck_timeout_sec=600.0) != []


def test_diagnose_five_codes() -> None:
    conn = _fresh()
    _pay(conn, "p_ok", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_ok", "p_ok", B, 1000, "PENDING", 110.0)
    _pay(conn, "p_missing", 2000, "CAPTURED", 100.0)
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_dup1", "p_dup", B, 3000, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_dup2", "p_dup", B, 3000, "SETTLED", 120.0)
    _pay(conn, "p_mismatch", 4000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_mis", "p_mismatch", B, 3999, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_orphan", "ghost", B, 700, "PENDING", 110.0)
    got = [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)]
    assert got == [
        ("ORPHAN_SETTLEMENT", "ghost"),
        ("DUPLICATE_SETTLEMENT", "p_dup"),
        ("AMOUNT_MISMATCH", "p_mismatch"),
        ("MISSING_SETTLEMENT", "p_missing"),
    ]


def test_diagnose_unknown_batch_raises() -> None:
    conn = _fresh()
    with pytest.raises(cs.UnknownBatch):
        cs.diagnose(conn, "nope", 10.0)


def test_diagnose_orphan_scope_and_status_filter() -> None:
    conn = _fresh()
    _pay(conn, "p_ok", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_ok", "p_ok", B, 1000, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_ghost1", "ghost", B, 110, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_ghost2", "ghost", B, 120, "SETTLED", 111.0)
    cs.insert_settlement(conn, "s_ghost3", "ghost", B, 130, "VOID", 112.0)
    cs.insert_settlement(conn, "s_ghost4", "ghost2", B, 140, "REJECTED", 113.0)
    cs.insert_settlement(conn, "s_ghost5", "ghost3", B2, 150, "PENDING", 114.0)
    issues = cs.diagnose(conn, B, 500.0)
    assert [(i.code, i.payment_id) for i in issues] == [
        ("ORPHAN_SETTLEMENT", "ghost"),
        ("ORPHAN_SETTLEMENT", "ghost"),
    ]
    assert "s_ghost1" in issues[0].detail and "s_ghost2" in issues[1].detail


def test_diagnose_missing_settlement_ignores_void_and_rejected() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s1", "p1", B, 1000, "VOID", 110.0)
    cs.insert_settlement(conn, "s2", "p1", B, 1000, "REJECTED", 111.0)
    _pay(conn, "p2", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s3", "p2", B, 1000, "PENDING", 110.0)
    _pay(conn, "p3", 1000, "AUTHORIZED", 100.0)
    got = [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)]
    assert got == [("MISSING_SETTLEMENT", "p1")]


def test_diagnose_amount_mismatch_skips_disputed() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "DISPUTED", 100.0)
    cs.insert_settlement(conn, "s1", "p1", B, 900, "PENDING", 110.0)
    _pay(conn, "p2", 1000, "SETTLED", 100.0)
    cs.insert_settlement(conn, "s2", "p2", B, 900, "SETTLED", 110.0)
    _pay(conn, "p3", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s3", "p3", B, 2000, "PENDING", 110.0)
    got = [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)]
    assert got == [("AMOUNT_MISMATCH", "p2"), ("AMOUNT_MISMATCH", "p3")]


def test_diagnose_duplicate_and_mismatch_sorted() -> None:
    conn = _fresh()
    _pay(conn, "p_a", 1000, "SUBMITTED", 0.0)
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s1", "p_dup", B, 3000, "PENDING", 100.0)
    cs.insert_settlement(conn, "s2", "p_dup", B, 2999, "PENDING", 101.0)
    got = [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 600.0)]
    assert got == [
        ("STUCK_SUBMITTED", "p_a"),
        ("AMOUNT_MISMATCH", "p_dup"),
        ("DUPLICATE_SETTLEMENT", "p_dup"),
    ]


def test_diagnose_is_read_only_and_detail_non_empty() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 0.0)
    _pay(conn, "p2", 2000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_orb", "ghost", B, 50, "PENDING", 100.0)
    before = [tuple(r) for r in conn.execute("SELECT * FROM payments ORDER BY payment_id").fetchall()]
    issues = cs.diagnose(conn, B, 700.0)
    after = [tuple(r) for r in conn.execute("SELECT * FROM payments ORDER BY payment_id").fetchall()]
    assert before == after
    assert conn.execute("SELECT COUNT(*) FROM recovery_log").fetchone()[0] == 0
    assert issues and all(i.detail for i in issues)


def test_diagnose_batch_isolation() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "CAPTURED", 100.0)
    _pay(conn, "p2", 1000, "CAPTURED", 100.0, batch=B2)
    cs.insert_settlement(conn, "s_cross", "p1", B2, 1000, "PENDING", 110.0)
    assert [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)] == [
        ("MISSING_SETTLEMENT", "p1")]
    assert [(i.code, i.payment_id) for i in cs.diagnose(conn, B2, 500.0)] == [
        ("MISSING_SETTLEMENT", "p2")]


# -- recovery ----------------------------------------------------------------
def test_recover_requeue_backoff() -> None:
    conn = _fresh()
    _pay(conn, "p_a", 1000, "SUBMITTED", 1000.0, attempts=0)
    _pay(conn, "p_b", 1000, "SUBMITTED", 1000.0, attempts=1)
    _pay(conn, "p_c", 1000, "SUBMITTED", 1000.0, attempts=2)
    report = cs.recover(conn, B, 2000.0, max_attempts=5)
    assert report.requeued == ("p_a", "p_b", "p_c")
    assert report.dead_lettered == ()
    rows = {str(r[0]): (str(r[1]), int(r[2]), float(r[3])) for r in conn.execute(
        "SELECT payment_id, status, attempts, next_attempt_at FROM payments").fetchall()}
    assert rows["p_a"] == ("AUTHORIZED", 1, 2002.0)
    assert rows["p_b"] == ("AUTHORIZED", 2, 2004.0)
    assert rows["p_c"] == ("AUTHORIZED", 3, 2008.0)
    logs = [str(r[0]) for r in conn.execute("SELECT action FROM recovery_log ORDER BY id").fetchall()]
    assert logs == ["REQUEUE", "REQUEUE", "REQUEUE"]


def test_recover_backoff_cap() -> None:
    conn = _fresh()
    _pay(conn, "p_cap", 1000, "SUBMITTED", 1000.0, attempts=6)
    report = cs.recover(conn, B, 2000.0, max_attempts=10)
    assert report.requeued == ("p_cap",)
    row = conn.execute("SELECT attempts, next_attempt_at FROM payments WHERE payment_id = 'p_cap'").fetchone()
    assert int(row[0]) == 7
    assert float(row[1]) == 2060.0


def test_recover_dead_letter_at_max_attempts() -> None:
    conn = _fresh()
    _pay(conn, "p_dead", 1000, "SUBMITTED", 1000.0, attempts=2)
    report = cs.recover(conn, B, 2000.0)
    assert report.dead_lettered == ("p_dead",)
    assert report.requeued == ()
    row = conn.execute("SELECT status, attempts FROM payments WHERE payment_id = 'p_dead'").fetchone()
    assert str(row[0]) == "FAILED"
    assert int(row[1]) == 3
    assert conn.execute("SELECT action FROM recovery_log WHERE payment_id = 'p_dead'").fetchone()[0] == "DEAD_LETTER"
    assert cs.diagnose(conn, B, 2000.0) == []


def test_recover_dead_letter_with_max_attempts_one() -> None:
    conn = _fresh()
    _pay(conn, "p_one", 1000, "SUBMITTED", 1000.0, attempts=0)
    report = cs.recover(conn, B, 1600.0, max_attempts=1)
    assert report.dead_lettered == ("p_one",)
    row = conn.execute("SELECT status, attempts FROM payments WHERE payment_id = 'p_one'").fetchone()
    assert (str(row[0]), int(row[1])) == ("FAILED", 1)


def test_recover_missing_settlement_idempotent() -> None:
    conn = _fresh()
    _pay(conn, "p_miss", 2500, "CAPTURED", 1000.0)
    report = cs.recover(conn, B, 2000.0)
    assert report.settlements_created == ("stl-p_miss-batch-001",)
    rows = conn.execute("SELECT settlement_id, amount_cents, status FROM settlements").fetchall()
    assert [(str(r[0]), int(r[1]), str(r[2])) for r in rows] == [("stl-p_miss-batch-001", 2500, "PENDING")]
    again = cs.recover(conn, B, 2000.0)
    assert again.diagnosed == ()
    assert again.settlements_created == ()
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 1
    rec = cs.reconcile(conn, B)
    assert rec["balanced"] is True
    assert rec["captured_cents"] == 2500
    assert rec["active_settlement_cents"] == 2500


def test_recover_duplicate_keeps_earliest() -> None:
    conn = _fresh()
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_late", "p_dup", B, 3000, "PENDING", 120.0)
    cs.insert_settlement(conn, "s_early", "p_dup", B, 3000, "SETTLED", 110.0)
    report = cs.recover(conn, B, 500.0)
    assert report.duplicates_voided == ("s_late",)
    statuses = {str(r[0]): str(r[1]) for r in conn.execute(
        "SELECT settlement_id, status FROM settlements").fetchall()}
    assert statuses == {"s_early": "SETTLED", "s_late": "VOID"}
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_duplicate_tie_break_by_settlement_id() -> None:
    conn = _fresh()
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_b", "p_dup", B, 3000, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_a", "p_dup", B, 3000, "PENDING", 110.0)
    report = cs.recover(conn, B, 500.0)
    assert report.duplicates_voided == ("s_b",)
    assert _active(conn, "p_dup") == [("s_a", "PENDING")]


def test_recover_duplicate_void_leaves_matching_amount_not_disputed() -> None:
    conn = _fresh()
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_early", "p_dup", B, 3000, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_late", "p_dup", B, 2999, "PENDING", 120.0)
    assert [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)] == [
        ("AMOUNT_MISMATCH", "p_dup"), ("DUPLICATE_SETTLEMENT", "p_dup")]
    report = cs.recover(conn, B, 500.0)
    assert report.duplicates_voided == ("s_late",)
    assert report.disputed == ()
    assert conn.execute("SELECT status FROM payments WHERE payment_id = 'p_dup'").fetchone()[0] == "CAPTURED"
    assert _logs(conn) == [("p_dup", "VOID_DUPLICATE", "DUPLICATE_SETTLEMENT")]
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_duplicate_void_kept_mismatch_disputed() -> None:
    conn = _fresh()
    _pay(conn, "p_dup", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_early", "p_dup", B, 2999, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_late", "p_dup", B, 3000, "PENDING", 120.0)
    report = cs.recover(conn, B, 500.0)
    assert report.duplicates_voided == ("s_late",)
    assert report.disputed == ("p_dup",)
    assert conn.execute("SELECT status FROM payments WHERE payment_id = 'p_dup'").fetchone()[0] == "DISPUTED"
    assert _logs(conn) == [
        ("p_dup", "VOID_DUPLICATE", "DUPLICATE_SETTLEMENT"),
        ("p_dup", "DISPUTE", "AMOUNT_MISMATCH"),
    ]
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_disputed_payment_duplicate_keeps_disputed_without_new_dispute_log() -> None:
    conn = _fresh()
    _pay(conn, "p_disp", 1000, "DISPUTED", 100.0)
    cs.insert_settlement(conn, "s1", "p_disp", B, 900, "PENDING", 110.0)
    cs.insert_settlement(conn, "s2", "p_disp", B, 1000, "PENDING", 120.0)
    assert [(i.code, i.payment_id) for i in cs.diagnose(conn, B, 500.0)] == [
        ("DUPLICATE_SETTLEMENT", "p_disp")]
    report = cs.recover(conn, B, 500.0)
    assert report.duplicates_voided == ("s2",)
    assert report.disputed == ()
    assert _logs(conn) == [("p_disp", "VOID_DUPLICATE", "DUPLICATE_SETTLEMENT")]
    assert conn.execute("SELECT status FROM payments WHERE payment_id = 'p_disp'").fetchone()[0] == "DISPUTED"
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_orphan_rejected_and_mismatch_disputed() -> None:
    conn = _fresh()
    _pay(conn, "p_mis", 4000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_mis", "p_mis", B, 3900, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_orph", "ghost", B, 700, "PENDING", 110.0)
    report = cs.recover(conn, B, 500.0)
    assert report.orphans_rejected == ("s_orph",)
    assert report.disputed == ("p_mis",)
    assert conn.execute("SELECT status FROM settlements WHERE settlement_id = 's_orph'").fetchone()[0] == "REJECTED"
    assert conn.execute("SELECT status FROM payments WHERE payment_id = 'p_mis'").fetchone()[0] == "DISPUTED"
    assert _logs(conn) == [
        ("ghost", "REJECT_ORPHAN", "ORPHAN_SETTLEMENT"),
        ("p_mis", "DISPUTE", "AMOUNT_MISMATCH"),
    ]
    rec = cs.reconcile(conn, B)
    assert rec["disputed"] == 1
    assert rec["balanced"] is False
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_orphan_multiple_same_ghost() -> None:
    conn = _fresh()
    _pay(conn, "p_ok", 1000, "SETTLED", 100.0)
    cs.insert_settlement(conn, "s_ok", "p_ok", B, 1000, "SETTLED", 110.0)
    cs.insert_settlement(conn, "s_g2", "ghost", B, 700, "SETTLED", 120.0)
    cs.insert_settlement(conn, "s_g1", "ghost", B, 600, "PENDING", 110.0)
    report = cs.recover(conn, B, 500.0)
    assert report.orphans_rejected == ("s_g1", "s_g2")
    statuses = {str(r[0]): str(r[1]) for r in conn.execute(
        "SELECT settlement_id, status FROM settlements WHERE payment_id = 'ghost'").fetchall()}
    assert statuses == {"s_g1": "REJECTED", "s_g2": "REJECTED"}
    assert cs.diagnose(conn, B, 500.0) == []


def test_recover_second_call_is_noop() -> None:
    conn = _fresh()
    _pay(conn, "p_stuck", 1000, "SUBMITTED", 1000.0, attempts=0)
    _pay(conn, "p_miss", 2000, "CAPTURED", 1000.0)
    _pay(conn, "p_dup", 3000, "CAPTURED", 1000.0)
    cs.insert_settlement(conn, "s1", "p_dup", B, 3000, "PENDING", 1001.0)
    cs.insert_settlement(conn, "s2", "p_dup", B, 3000, "PENDING", 1002.0)
    first = cs.recover(conn, B, 2000.0)
    assert first.diagnosed
    log_count = conn.execute("SELECT COUNT(*) FROM recovery_log").fetchone()[0]
    assert log_count == 3
    second = cs.recover(conn, B, 2000.0)
    assert second.diagnosed == ()
    assert (second.requeued, second.dead_lettered, second.settlements_created,
            second.duplicates_voided, second.orphans_rejected, second.disputed) == ((),) * 6
    assert conn.execute("SELECT COUNT(*) FROM recovery_log").fetchone()[0] == log_count


def test_recover_no_issue_batch_returns_empty() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SETTLED", 100.0)
    cs.insert_settlement(conn, "s1", "p1", B, 1000, "SETTLED", 110.0)
    report = cs.recover(conn, B, 500.0)
    assert report.batch_id == B
    assert report.diagnosed == ()
    assert (report.requeued, report.dead_lettered, report.settlements_created,
            report.duplicates_voided, report.orphans_rejected, report.disputed) == ((),) * 6
    assert conn.execute("SELECT COUNT(*) FROM recovery_log").fetchone()[0] == 0


def test_recover_cross_batch_isolation() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "CAPTURED", 100.0)
    _pay(conn, "p2", 2000, "CAPTURED", 100.0, batch=B2)
    cs.insert_settlement(conn, "s_ghost", "ghost", B2, 100, "PENDING", 110.0)
    first = cs.recover(conn, B, 500.0)
    assert first.settlements_created == ("stl-p1-batch-001",)
    assert first.orphans_rejected == ()
    assert conn.execute("SELECT status FROM settlements WHERE settlement_id = 's_ghost'").fetchone()[0] == "PENDING"
    second = cs.recover(conn, B2, 500.0)
    assert second.settlements_created == ("stl-p2-batch-002",)
    assert second.orphans_rejected == ("s_ghost",)


def test_recover_unknown_batch_raises() -> None:
    conn = _fresh()
    with pytest.raises(cs.UnknownBatch):
        cs.recover(conn, "nope", 10.0)


def test_recover_invalid_max_attempts() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 0.0)
    for bad in (0, -1, True, False, 1.5, "3", None):
        with pytest.raises(cs.InvalidArgument):
            cs.recover(conn, B, 700.0, max_attempts=bad)


# -- checkpoint / resume / reconcile ----------------------------------------
def test_resume_paginates_and_advances_cursor() -> None:
    conn = _fresh()
    for i in range(1, 6):
        _pay(conn, f"p{i}", 1000, "SUBMITTED", 100.0)
    page1 = cs.resume(conn, B, 500.0, limit=2)
    assert [p.payment_id for p in page1] == ["p1", "p2"]
    assert cs.get_checkpoint(conn, B) == "p2"
    page2 = cs.resume(conn, B, 500.0, limit=2)
    assert [p.payment_id for p in page2] == ["p3", "p4"]
    page3 = cs.resume(conn, B, 500.0, limit=2)
    assert [p.payment_id for p in page3] == ["p5"]
    assert cs.get_checkpoint(conn, B) == "p5"
    assert cs.resume(conn, B, 500.0, limit=2) == []
    assert cs.get_checkpoint(conn, B) == "p5"


def test_resume_returns_payment_fields() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1299, "SUBMITTED", 100.0, attempts=2)
    conn.execute("UPDATE payments SET next_attempt_at = 166.0, updated_at = 155.0 WHERE payment_id = 'p1'")
    page = cs.resume(conn, B, 500.0, limit=1)
    assert len(page) == 1
    p = page[0]
    assert (p.payment_id, p.batch_id, p.merchant_id, p.amount_cents, p.status, p.attempts,
            p.next_attempt_at, p.updated_at) == ("p1", B, "m-1", 1299, "SUBMITTED", 2, 166.0, 155.0)


def test_resume_new_rows_after_cursor() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 100.0)
    _pay(conn, "p2", 1000, "SUBMITTED", 100.0)
    assert [p.payment_id for p in cs.resume(conn, B, 500.0, limit=1)] == ["p1"]
    _pay(conn, "p0", 1000, "SUBMITTED", 100.0)
    _pay(conn, "p3", 1000, "SUBMITTED", 100.0)
    assert [p.payment_id for p in cs.resume(conn, B, 500.0, limit=10)] == ["p2", "p3"]
    assert cs.get_checkpoint(conn, B) == "p3"


def test_resume_unknown_batch_and_bad_limit() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 100.0)
    with pytest.raises(cs.UnknownBatch):
        cs.resume(conn, "nope", 500.0)
    for bad in (0, -1, True, False, 1.5, "2", None):
        with pytest.raises(cs.InvalidArgument):
            cs.resume(conn, B, 500.0, limit=bad)


def test_checkpoint_regression_raises() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 100.0)
    assert cs.advance_checkpoint(conn, B, "p3", 10.0) == "p3"
    assert cs.advance_checkpoint(conn, B, "p3", 11.0) == "p3"
    with pytest.raises(cs.CheckpointRegression):
        cs.advance_checkpoint(conn, B, "p2", 12.0)
    assert cs.get_checkpoint(conn, B) == "p3"
    assert cs.advance_checkpoint(conn, B, "p4", 13.0) == "p4"
    assert cs.get_checkpoint(conn, B) == "p4"


def test_checkpoint_invalid_arguments() -> None:
    conn = _fresh()
    assert cs.get_checkpoint(conn, B) is None
    with pytest.raises(cs.InvalidArgument):
        cs.advance_checkpoint(conn, B, "", 1.0)
    with pytest.raises(cs.InvalidArgument):
        cs.advance_checkpoint(conn, "", "p1", 1.0)
    assert cs.get_checkpoint(conn, B) is None


def test_reconcile_balanced_and_unknown_batch() -> None:
    conn = _fresh()
    _pay(conn, "p1", 5000, "SETTLED", 100.0)
    _pay(conn, "p2", 3000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s1", "p1", B, 5000, "SETTLED", 110.0)
    cs.insert_settlement(conn, "s2", "p2", B, 3000, "PENDING", 110.0)
    rec = cs.reconcile(conn, B)
    assert rec["payments_total"] == 2
    assert rec["payments_settled"] == 1
    assert rec["captured_cents"] == 8000
    assert rec["active_settlement_cents"] == 8000
    assert rec["balanced"] is True
    assert rec["dead_letters"] == 0
    assert rec["disputed"] == 0
    assert rec["recovery_actions"] == 0
    conn.execute("UPDATE settlements SET status = 'VOID' WHERE settlement_id = 's2'")
    rec2 = cs.reconcile(conn, B)
    assert rec2["balanced"] is False
    assert rec2["active_settlement_cents"] == 5000
    with pytest.raises(cs.UnknownBatch):
        cs.reconcile(conn, "missing")


def test_reconcile_counts_dead_letters_disputed_and_actions() -> None:
    conn = _fresh()
    _pay(conn, "p_dead", 1000, "SUBMITTED", 0.0, attempts=2)
    _pay(conn, "p_mis", 4000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_mis", "p_mis", B, 3900, "PENDING", 110.0)
    _pay(conn, "p_ok", 5000, "SETTLED", 100.0)
    cs.insert_settlement(conn, "s_ok", "p_ok", B, 5000, "SETTLED", 110.0)
    cs.recover(conn, B, 600.0)
    rec = cs.reconcile(conn, B)
    assert rec["payments_total"] == 3
    assert rec["payments_settled"] == 1
    assert rec["captured_cents"] == 5000
    assert rec["active_settlement_cents"] == 8900
    assert rec["balanced"] is False
    assert rec["dead_letters"] == 1
    assert rec["disputed"] == 1
    assert rec["recovery_actions"] == 2


def test_reconcile_excludes_void_rejected_and_other_batches() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "CAPTURED", 100.0)
    cs.insert_settlement(conn, "s_ok", "p1", B, 1000, "PENDING", 110.0)
    cs.insert_settlement(conn, "s_void", "p1", B, 1000, "VOID", 111.0)
    cs.insert_settlement(conn, "s_rej", "ghost", B, 500, "REJECTED", 112.0)
    cs.insert_settlement(conn, "s_other", "p1", B2, 777, "PENDING", 113.0)
    for i in range(3):
        conn.execute(
            "INSERT INTO recovery_log (batch_id, payment_id, action, code, detail, at) "
            "VALUES (?, 'p1', 'NOOP', 'X', 'd', 1.0)", (B2 if i else B,))
    rec = cs.reconcile(conn, B)
    assert rec["active_settlement_cents"] == 1000
    assert rec["balanced"] is True
    assert rec["recovery_actions"] == 1


# -- input validation --------------------------------------------------------
def test_invalid_arguments() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "SUBMITTED", 100.0)
    with pytest.raises(cs.InvalidArgument):
        cs.resume(conn, B, 500.0, limit=0)
    with pytest.raises(cs.InvalidArgument):
        cs.insert_payment(conn, "p2", B, "m-1", -5, "SUBMITTED", 100.0)
    with pytest.raises(cs.InvalidArgument):
        cs.insert_payment(conn, "p3", B, "m-1", 5, "BOGUS", 100.0)
    with pytest.raises(cs.InvalidArgument):
        cs.diagnose(conn, B, 500.0, stuck_timeout_sec=0)
    with pytest.raises(cs.InvalidArgument):
        cs.diagnose(conn, B, 500.0, stuck_timeout_sec=-1.0)
    with pytest.raises(cs.InvalidArgument):
        cs.diagnose(conn, B, 500.0, stuck_timeout_sec=True)


def test_insert_payment_validation() -> None:
    conn = _fresh()
    bad_calls = [
        ("", B, "m-1", 100, "SUBMITTED", 0),
        ("p1", "", "m-1", 100, "SUBMITTED", 0),
        ("p1", B, "", 100, "SUBMITTED", 0),
        ("p1", B, "m-1", 0, "SUBMITTED", 0),
        ("p1", B, "m-1", True, "SUBMITTED", 0),
        ("p1", B, "m-1", 1.5, "SUBMITTED", 0),
        ("p1", B, "m-1", "100", "SUBMITTED", 0),
    ]
    for args in bad_calls:
        with pytest.raises(cs.InvalidArgument):
            cs.insert_payment(conn, args[0], args[1], args[2], args[3], args[4], 0.0)
    for bad_attempts in (-1, True, 1.5, "0"):
        with pytest.raises(cs.InvalidArgument):
            cs.insert_payment(conn, "p1", B, "m-1", 100, "SUBMITTED", 0.0, attempts=bad_attempts)
    assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0


def test_insert_settlement_validation() -> None:
    conn = _fresh()
    _pay(conn, "p1", 1000, "CAPTURED", 100.0)
    bad_calls = [
        ("", "p1", B, 100, "PENDING"),
        ("s1", "", B, 100, "PENDING"),
        ("s1", "p1", "", 100, "PENDING"),
        ("s1", "p1", B, 100, "BOGUS"),
        ("s1", "p1", B, 0, "PENDING"),
        ("s1", "p1", B, -5, "PENDING"),
        ("s1", "p1", B, True, "PENDING"),
        ("s1", "p1", B, 1.5, "PENDING"),
    ]
    for sid, pid, bid, amount, status in bad_calls:
        with pytest.raises(cs.InvalidArgument):
            cs.insert_settlement(conn, sid, pid, bid, amount, status, 100.0)
    assert conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0] == 0
