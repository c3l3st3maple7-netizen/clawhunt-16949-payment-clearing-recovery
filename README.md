# Harbor 任务环境 · #16949 支付清结算批处理故障诊断与恢复：停滞交易定位、有界退避重排、结算单修复与断点续跑

- 类型：故障诊断与恢复 · 领域：支付清结算 · 难度：expert · 超长程（Ultra Long Horizon，估算 18h / 72h 窗口）
- 运行时：Python 3.12.16 + SQLite（标准库 `sqlite3` 单文件），**无网络、无第三方运行期依赖**
- 入口：`sh scripts/run.sh`（版本 → 结构校验 → 空提交必失败 → 参考解注入 → 变异测试 → 参考解 pytest -v → ruff → mypy）

## 目录（1:1 文件清单）

| 路径 | 说明 |
|---|---|
| `task.yaml` | Harbor 任务定义（id=16949、expert、harbor、grading 开关） |
| `instruction.md` | 完整任务说明（背景、逐字公共 API 与常量、表结构、6 条目标、异常与边界、判分、交付物） |
| `milestones.json` | 6 个里程碑拆解、`depends_on` + 显式 `edges`（7 条）、每里程碑检查点/检查命令、遥测字段与 `log_path` |
| `docs/dag.md` | 依赖图（Mermaid）+ 里程碑检查点表 + 遥测说明 |
| `environment/README.md` | 运行时/网络/依赖说明与复现步骤 |
| `environment/requirements-dev.txt` | 仅判分工具：`pytest>=8`、`ruff>=0.5`、`mypy>=1.10`、`PyYAML>=6.0` |
| `environment/check_env.py` | 运行时自检（Python ≥ 3.12、sqlite ≥ 3.35、关键文件与判分工具齐全） |
| `starter/app/{__init__,clearing_recovery}.py` | 空提交骨架（192 字节 `NotImplementedError` 桩） |
| `solution/solve.sh` + `solution/app/{__init__,clearing_recovery}.py` | 参考解注入脚本与完整参考实现（约 17 KB） |
| `tests/test_outputs.py` | 判分测试（49 条：11 条包级检查 + 38 条行为/边界/对抗性用例，含禁网夹具） |
| `scripts/run.sh` | 一键 gates（`100755`），结果写入 `docs/test-results.txt`（已脱敏绝对路径） |
| `scripts/validate_structure.py` | 结构/DAG/遥测/审计/许可/变异/确定性/参数化 SQL 静态校验 |
| `scripts/mutation_check.py` | 变异测试：15 个语义变异体全部被杀 → `docs/mutation_report.json` |
| `scripts/run_milestones.py` | 按拓扑序回放里程碑检查并写 `docs/run-telemetry.jsonl` |
| `docs/SOURCES.md` / `docs/PROVENANCE.md` / `LICENSE` | 来源与授权说明、可追溯与对抗性 QA 加固记录、授权全文 |
| `docs/audit_record.json` / `docs/model-trial.md` / `docs/anti-cheat-audit.md` | 模型试做（completed/passed）与反作弊审计（6 项 pass） |
| `docs/test-results.txt` / `docs/mutation_report.json` / `docs/run-telemetry.jsonl` | 实测产物（每次 gate 重新生成） |
| `.github/workflows/ci.yml` | GitHub Actions：Python 3.12 上跑 `check_env.py` + `sh scripts/run.sh` + 遥测回放 |
| `.gitignore` | 排除缓存、venv、试做目录、临时 DB |

## 复现（干净环境）

```sh
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -r environment/requirements-dev.txt
python environment/check_env.py
sh scripts/run.sh
python3 scripts/run_milestones.py
```

## 实测结果（Python 3.12.16，见 `docs/test-results.txt`）

- 结构校验：`ok: true`（6 milestones / 7 dag_edges / acyclic / telemetry_rows 6 / mutants 15）
- 空提交：退出码非 0 — `38 failed, 11 passed`（starter 桩全部行为用例报错）
- 参考解：`49 passed`（见 `docs/test-results.txt`）
- 变异测试：**15/15 killed，kill_rate 1.0**
- `ruff`：`All checks passed!` · `mypy`：`Success: no issues found in 2 source files`
- 模型试做（洁净室，仅依据 `instruction.md` + `starter/`）：`49 passed in 0.24s`（tokens 估算 in 2869 / out 3696，见 `docs/audit_record.json`）

## 验收标准（AC）1:1 对照

| # | 验收标准 | 交付物 / 机制 | 测试 / 证据 |
|---|---|---|---|
| 1 | 一个 Harbor 任务环境「支付清结算·故障诊断与恢复」：任务说明、环境、参考解、判分测试齐全，环境可稳定复现 | `task.yaml`、`instruction.md`、`environment/`、`solution/`、`tests/`、`scripts/run.sh`（100755） | `test_task_yaml_and_layout`、`test_environment_manifest`、`test_instruction_documents_public_api`；`sh scripts/run.sh` 退出 0 |
| 2 | 参考解通过判分，空提交不通过 | `solution/solve.sh` 注入参考实现；starter 为 `NotImplementedError` 桩 | `scripts/run.sh` 第 2/7 步（空提交 38 failed, 11 passed，exit 1）与第 5/7 步（参考解 49 passed） |
| 3 | 测试经变异测试验证并附结果 | `scripts/mutation_check.py` 15 个语义变异体 → `docs/mutation_report.json`（含每个变异体失败用例） | `test_mutation_report`（mutants 15, killed 15, kill_rate 1.0） |
| 4 | 附里程碑拆解、依赖图、各里程碑检查点 | `milestones.json`（6 里程碑 + 7 条显式 `edges`）、`docs/dag.md`（Mermaid）、`docs/run-telemetry.jsonl`（6 行 8 字段） | `test_milestones_dag`、`test_telemetry_records`、`scripts/run_milestones.py` 6/6 exit 0 |
| 5 | 交付前完成一次模型试做与反作弊审计并附记录 | `docs/audit_record.json`、`docs/model-trial.md`、`docs/anti-cheat-audit.md` | `test_audit_record_schema`（completed/passed、tokens、6 项检查全 pass） |
| 6 | 附来源与授权说明 | `docs/SOURCES.md`、`docs/PROVENANCE.md`、`LICENSE` | `test_sources_license`（原创/AI 训练/授权/许可/不含任何真实生产数据；LICENSE 含 AI training/evaluation/modify/redistribute） |

## 任务实现摘要（参考解 · `app/clearing_recovery.py`）

- 表：`payments`、`settlements`、`checkpoints`、`recovery_log`（`init_db` 幂等建表；全部 SQL 参数化）。
- `diagnose(conn, batch_id, now, stuck_timeout_sec=600)`：按 `(payment_id, code)` 排序返回 `STUCK_SUBMITTED`（`SUBMITTED` 且 `now-updated_at >= 600` 含等号）、`MISSING_SETTLEMENT`（`CAPTURED` 无同批次有效结算单）、`DUPLICATE_SETTLEMENT`（同批次有效结算单多于一张）、`AMOUNT_MISMATCH`（未 `DISPUTED` 且任一有效结算单金额不等）、`ORPHAN_SETTLEMENT`（本批次 `PENDING`/`SETTLED` 结算单的 `payment_id` 不在 `payments`）；只读；未知批次 `UnknownBatch`。
- `recover(conn, batch_id, now, max_attempts=3)`：按 `payment_id` 升序、每笔固定顺序 ① `DUPLICATE_SETTLEMENT` 按 `(created_at, settlement_id)` 留最早其余 `VOID`（`VOID_DUPLICATE`）→ ② `ORPHAN_SETTLEMENT` 置 `REJECTED`（`REJECT_ORPHAN`）→ ③ 作废后重判金额不符置 `DISPUTED`（`DISPUTE`）→ ④ `STUCK_SUBMITTED` 累加 attempts，`new>=max_attempts` 置 `FAILED`（`DEAD_LETTER`），否则 `AUTHORIZED` 且 `next_attempt_at=now+min(2**new,60)`（`REQUEUE`）→ ⑤ `MISSING_SETTLEMENT` 以 `stl-{payment_id}-{batch_id}` 幂等补建 `PENDING`（`CREATE_SETTLEMENT`）；单事务 `commit`，异常 `rollback`；二次调用 `diagnosed` 为空、日志不增。
- `get_checkpoint`/`advance_checkpoint`/`resume`：`resume` 按 `payment_id` 字典序返回游标之后至多 `limit` 条 `Payment` 并推进游标；游标只前进不后退（`CheckpointRegression`），相等幂等返回。
- `reconcile`: 返回 `payments_total`、`payments_settled`、`captured_cents`（CAPTURED+SETTLED）、`active_settlement_cents`（同批次 PENDING+SETTLED）、`balanced`、`dead_letters`、`disputed`、`recovery_actions`。
- 输入校验：`limit`/`max_attempts`/`stuck_timeout_sec`/金额/attempts 拒绝 `bool` 与非正值；未知批次 `UnknownBatch`；其余非法参数 `InvalidArgument`。

## 已知范围与限制

- 本任务为离线环境（SQLite 单文件、无网络），不含真实支付网关、消息队列或分布式锁；并发安全依赖 SQLite 事务语义，未考核多进程竞争。
- 仅提供 Python 3.12 目标环境（CI 与本地均为 3.12.x）。
- 批次存在性以 `payments` 表为准：仅含孤儿结算单而无交易的批次视为未知批次（已在 `instruction.md` 写明）。
- 模型试做由任务作者同系列模型在隔离目录完成，非第三方盲测；token 数为字符数估算。
