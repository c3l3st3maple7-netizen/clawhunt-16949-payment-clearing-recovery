# 里程碑拆解与依赖图 · #16949

## 依赖图（Mermaid）

```mermaid
graph TD
  M1["M1 环境与表结构骨架<br/>check_env.py + validate_structure.py"]
  M2["M2 五类故障诊断与边界<br/>pytest -k 'diagnose'"]
  M3["M3 停滞重排与死信<br/>pytest -k 'requeue or backoff or dead_letter'"]
  M4["M4 结算单修复与隔离<br/>pytest -k 'missing or duplicate or orphan or mismatch or settlement'"]
  M5["M5 断点续跑与对账<br/>pytest -k 'resume or checkpoint or reconcile or idempotent or second_call'"]
  M6["M6 判分测试、变异、审计与文档<br/>sh scripts/run.sh"]
  M1 --> M2
  M2 --> M3
  M2 --> M4
  M3 --> M5
  M4 --> M5
  M4 --> M6
  M5 --> M6
```

## 里程碑与检查点

| 里程碑 | 依赖 | 检查点 | 检查命令 | 估算（分钟） |
|---|---|---|---|---|
| M1 环境与表结构骨架 | — | Python ≥ 3.12、SQLite ≥ 3.35、关键文件齐全；task.yaml / instruction.md / validate_structure.py 通过 | `python3 environment/check_env.py && python3 scripts/validate_structure.py` | 90 |
| M2 五类故障诊断与边界 | M1 | STUCK_SUBMITTED 600 等号边界、MISSING/DUPLICATE/ORPHAN/AMOUNT_MISMATCH 精确、DISPUTED 排除、批次隔离、(payment_id, code) 排序稳定、UnknownBatch | `python3 -m pytest tests/test_outputs.py -k 'diagnose' -q` | 90 |
| M3 停滞重排与死信 | M2 | 退避 2**attempts 封顶 60、达 max_attempts 进死信（含 max_attempts=1）、attempts 累加、非法 max_attempts 抛 InvalidArgument | `python3 -m pytest tests/test_outputs.py -k 'requeue or backoff or dead_letter' -q` | 90 |
| M4 结算单修复与隔离 | M2 | 确定性主键 stl-{payment_id}-{batch_id} 补建幂等、重复单保留最早（并列按 settlement_id）、作废后重判金额不符、孤儿 REJECTED、金额不符 DISPUTED | `python3 -m pytest tests/test_outputs.py -k 'missing or duplicate or orphan or mismatch or settlement' -q` | 90 |
| M5 断点续跑与对账 | M3, M4 | resume 分页字典序推进游标、CheckpointRegression、reconcile 八字段计数、recover 二次调用幂等 | `python3 -m pytest tests/test_outputs.py -k 'resume or checkpoint or reconcile or idempotent or second_call' -q` | 90 |
| M6 判分测试、变异、审计与文档 | M4, M5 | 空提交失败、参考解全通过、全部变异被杀、ruff/mypy 0 | `sh scripts/run.sh` | 150 |

依赖边（7 条）：M1→M2, M2→M3, M2→M4, M3→M5, M4→M5, M4→M6, M5→M6（与 `milestones.json` 的 `edges` 一致）。

## 遥测记录

`scripts/run_milestones.py` 按拓扑序回放每个里程碑的检查命令，并写出 `docs/run-telemetry.jsonl`；
每行包含 `milestone_id, timestamp, started_at, finished_at, wait_ms, tokens_in, tokens_out, agent_turns`
（另附 `check`, `exit_code`, `duration_ms`, `mode`）。回放为确定性 shell / pytest 工作，不调用 LLM，
因此 token 与 turn 计数为 0；`wait_ms` 记录检查前的外部等待（回放无等待，为 0）；
`started_at`/`finished_at`/`timestamp` 为真实 UTC 时间戳，`duration_ms` 为实测耗时。
