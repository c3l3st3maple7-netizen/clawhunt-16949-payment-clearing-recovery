# 任务：支付清结算批处理故障诊断与恢复：停滞交易定位、有界退避重排、结算单修复与断点续跑

## 背景
清结算批处理在发布中断后留下一堆半成品：有的交易卡在 `SUBMITTED` 超过十分钟无人处理，有的已扣款（`CAPTURED`）却没有结算单，
有的同一笔交易生成了两张有效结算单，还有的结算单找不到对应交易或金额对不上；而批次重跑时游标被回写到更早的位置导致重复处理。
团队需要把这套故障诊断与恢复流程做成可复现、可判分的工程环境来考核定位、修复、幂等与留痕。

## 目标（交付的参考解须全部满足）

实现模块 `app/clearing_recovery.py`，对外公共接口如下（判分测试按名称导入并断言）：

- 常量：`STUCK_TIMEOUT_SEC = 600.0`、`MAX_ATTEMPTS = 3`、`BACKOFF_CAP_SEC = 60.0`；
  `PAYMENT_STATUSES = ("INITIATED", "AUTHORIZED", "SUBMITTED", "CAPTURED", "SETTLED", "FAILED", "DISPUTED")`；
  `ACTIVE_SETTLEMENT_STATUSES = ("PENDING", "SETTLED")`（有效结算单状态）；
  `SETTLEMENT_STATUSES = ("PENDING", "SETTLED", "VOID", "REJECTED")`。
- 数据结构（frozen dataclass）：
  - `Issue(code: str, payment_id: str, detail: str)`，`detail` 为非空说明文本；
  - `RecoveryReport(batch_id, diagnosed, requeued, dead_lettered, settlements_created, duplicates_voided, orphans_rejected, disputed)`，
    其中 `diagnosed` 为 `tuple[Issue, ...]`，其余六个结果字段为 `tuple[str, ...]`；
  - `Payment(payment_id, batch_id, merchant_id, amount_cents, status, attempts, next_attempt_at, updated_at)`。
- 异常：`UnknownBatch(KeyError)`、`CheckpointRegression(ValueError)`、`InvalidArgument(ValueError)`。
- 函数：`init_db(conn)`、`insert_payment(conn, payment_id, batch_id, merchant_id, amount_cents, status, now, attempts=0)`、
  `insert_settlement(conn, settlement_id, payment_id, batch_id, amount_cents, status, now)`、
  `diagnose(conn, batch_id, now, stuck_timeout_sec=STUCK_TIMEOUT_SEC) -> list[Issue]`、
  `recover(conn, batch_id, now, max_attempts=MAX_ATTEMPTS) -> RecoveryReport`、
  `get_checkpoint(conn, batch_id) -> str | None`、`advance_checkpoint(conn, batch_id, cursor, now) -> str`、
  `resume(conn, batch_id, now, limit=100) -> list[Payment]`、`reconcile(conn, batch_id) -> dict[str, object]`。

1. **表结构与基础操作**：`init_db(conn)` 幂等建表（`CREATE TABLE IF NOT EXISTS`）并提交：
   - `payments(payment_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, merchant_id TEXT NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL)`
   - `settlements(settlement_id TEXT PRIMARY KEY, payment_id TEXT NOT NULL, batch_id TEXT NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL)`
   - `checkpoints(batch_id TEXT PRIMARY KEY, cursor TEXT NOT NULL, updated_at REAL NOT NULL)`
   - `recovery_log(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, payment_id TEXT NOT NULL, action TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL)`
   - **批次存在性**：以 `payments` 表中是否存在该 `batch_id` 的行为准；不存在时 `diagnose`/`recover`/`resume`/`reconcile` 抛 `UnknownBatch`（仅含孤儿结算单的批次视为未知批次）。`get_checkpoint`/`advance_checkpoint` 不做批次存在性检查。
   - `insert_payment`：`payment_id`/`batch_id`/`merchant_id` 为空、`status` 不在 `PAYMENT_STATUSES`、`amount_cents` 不是正整数（拒绝 `bool`）、`attempts` 不是非负整数（拒绝 `bool`）均抛 `InvalidArgument`；成功插入 `next_attempt_at=0`、`updated_at=now`（不自动提交）。
   - `insert_settlement`：`settlement_id`/`payment_id`/`batch_id` 为空、`status` 不在 `SETTLEMENT_STATUSES`、`amount_cents` 不是正整数（拒绝 `bool`）均抛 `InvalidArgument`；成功插入 `created_at=now`（不自动提交）。
   - **有效结算单**：同一 `batch_id` 下、`payment_id` 相同、`status IN ('PENDING', 'SETTLED')` 的结算单行。

2. **diagnose(conn, batch_id, now, stuck_timeout_sec=600)**：
   - 输入校验：`stuck_timeout_sec` 必须为 `> 0` 的数值（拒绝 `bool`），否则 `InvalidArgument`；未知批次 `UnknownBatch`。本函数只读、不写库。
   - 按 `(payment_id, code)` 升序返回 `list[Issue]`（同 `payment_id` 与 `code` 时按 `detail` 升序打破平局），五类诊断码：
     - `STUCK_SUBMITTED`：`status == 'SUBMITTED'` 且 `now - updated_at >= stuck_timeout_sec`（**含等号边界**）；`payment_id` 为该交易；
     - `MISSING_SETTLEMENT`：`status == 'CAPTURED'` 且该交易没有任何有效结算单（`VOID`/`REJECTED` 不算有效）；
     - `DUPLICATE_SETTLEMENT`：该交易有**多于一张**有效结算单；
     - `AMOUNT_MISMATCH`：该交易**未处于** `DISPUTED` 且任一有效结算单的 `amount_cents` 不等于交易 `amount_cents`；
     - `ORPHAN_SETTLEMENT`：本批次内状态为 `PENDING`/`SETTLED` 的结算单，其 `payment_id` 在 `payments` 表中不存在（不限定 `payments.batch_id`）；`Issue.payment_id` 取结算单上的 `payment_id`（幽灵 ID），`detail` 含 `settlement_id`；同一幽灵 ID 多张则各报一条。
   - 同一交易可同时命中多条诊断码（如同时 `AMOUNT_MISMATCH` 与 `DUPLICATE_SETTLEMENT`）。

3. **recover(conn, batch_id, now, max_attempts=3)**：
   - 输入校验：`max_attempts` 必须为 `>= 1` 的正整数（拒绝 `bool`），否则 `InvalidArgument`；未知批次 `UnknownBatch`。
   - 先调用 `diagnose(conn, batch_id, now)`（默认 `stuck_timeout_sec=600`），按 `payment_id` 升序对每个命中问题集合逐个处理；每笔交易内固定顺序为 ①→⑤，**每一步都写 `recovery_log`**（`action` 与 `code` 如下）：
     - ① `DUPLICATE_SETTLEMENT`：把该交易有效结算单按 `(created_at, settlement_id)` 升序排列，保留最早一张，其余置 `status='VOID'`；每作废一张写 `action='VOID_DUPLICATE'`, `code='DUPLICATE_SETTLEMENT'`, `detail` 含被作废的 `settlement_id`，并把该 `settlement_id` 计入 `duplicates_voided`。
     - ② `ORPHAN_SETTLEMENT`：把本批次内该幽灵 `payment_id` 的全部 `PENDING`/`SETTLED` 结算单置 `status='REJECTED'`；每张写 `action='REJECT_ORPHAN'`, `code='ORPHAN_SETTLEMENT'`, `detail` 含 `settlement_id`，计入 `orphans_rejected`；随后**结束该幽灵 ID 的处理**（不再做后续步骤）。
     - ③ 金额不符判断（**以第①步作废重复单之后剩余的有效结算单为准**）：若该交易 `status != 'DISPUTED'` 且剩余有效结算单中有 `amount_cents` 不等于交易金额者，则把交易置 `status='DISPUTED'`、`updated_at=now`，写 `action='DISPUTE'`, `code='AMOUNT_MISMATCH'`，计入 `disputed`，并结束该交易处理（不再做④⑤）。作废重复单后剩余金额一致则不置 `DISPUTED`。
     - ④ `STUCK_SUBMITTED`（且当前 `status == 'SUBMITTED'`）：`new_attempts = attempts + 1` 累加。
       - `new_attempts >= max_attempts` → 交易置 `status='FAILED'`、`attempts=new_attempts`、`updated_at=now`（`next_attempt_at` 不变），写 `action='DEAD_LETTER'`, `code='STUCK_SUBMITTED'`, `detail` 含 `attempts=new_attempts`，计入 `dead_lettered`；
       - 否则 → 交易置 `status='AUTHORIZED'`、`attempts=new_attempts`、`next_attempt_at = now + min(2 ** new_attempts, BACKOFF_CAP_SEC)`（`attempts` 为**累加后的值**，封顶 60 秒）、`updated_at=now`，写 `action='REQUEUE'`, `code='STUCK_SUBMITTED'`，计入 `requeued`。
     - ⑤ `MISSING_SETTLEMENT`：以确定性主键 `stl-{payment_id}-{batch_id}` 幂等补建一张 `status='PENDING'`、`amount_cents` 等于交易金额、`created_at=now` 的结算单；若该主键已存在则跳过；仅新建时写 `action='CREATE_SETTLEMENT'`, `code='MISSING_SETTLEMENT'`, `detail=settlement_id`，计入 `settlements_created`。
   - 结果各元组均按处理顺序（即 `payment_id` 升序）排列；`diagnosed` 为本次 `diagnose` 返回的完整列表；所有状态变更在同一连接事务内完成并在结束时 `commit`，中途异常则 `rollback` 后再抛出。

4. **recover 幂等**：对同一数据库第二次调用 `recover` 时 `diagnosed` 为空、六个结果元组均为空、`recovery_log` 行数不再增长（`DISPUTED` 交易不再命中 `AMOUNT_MISMATCH`，`VOID`/`REJECTED` 结算单不再计入有效或孤儿）。

5. **断点续跑与游标**：
   - `get_checkpoint(conn, batch_id) -> str | None`：返回已存游标，不存在返回 `None`。
   - `advance_checkpoint(conn, batch_id, cursor, now) -> str`：`batch_id` 或 `cursor` 为空抛 `InvalidArgument`；新游标**小于**已存游标抛 `CheckpointRegression`（相等允许并原样返回，不报错不回退）；更大或尚无游标则 upsert 写入并 `commit`、返回 `cursor`。游标比较为文本字典序（SQLite `TEXT` 二进制序）。
   - `resume(conn, batch_id, now, limit=100) -> list[Payment]`：`limit` 必须是正整数（`bool`、0、负数、非整数均抛 `InvalidArgument`）；未知批次抛 `UnknownBatch`；按 `payment_id` 升序返回该批次 `payment_id > 当前游标`（无游标视为空串）的至多 `limit` 条 `Payment` 全部字段；本页非空时把游标推进到本页最后一条 `payment_id`（`commit`），空页不推进。
   - `reconcile(conn, batch_id) -> dict`：未知批次抛 `UnknownBatch`；返回
     `{"payments_total": 该批次交易数, "payments_settled": status='SETTLED' 的交易数, "captured_cents": status 属于 CAPTURED/SETTLED 的交易金额合计, "active_settlement_cents": 该批次 status 属于 PENDING/SETTLED 的结算单金额合计, "balanced": captured_cents == active_settlement_cents, "dead_letters": status='FAILED' 的交易数, "disputed": status='DISPUTED' 的交易数, "recovery_actions": 该批次 recovery_log 行数}`（金额为空时合计为 0）。

## 环境约定
- Python 3.12，仅标准库 + sqlite3（SQLite 清结算故障库 payments / settlements / checkpoints / recovery_log），无网络访问，无第三方 SDK，不得读取或导入判分测试。
- 交付目录 `app/`（包内模块 `clearing_recovery.py`），`HARBOR_WORKDIR` 指向提交根目录。
- 金额统一用整数分（cents）；时间戳用 Unix 秒（float）；时区无关；所有时间由调用方以 `now` 传入，实现不得依赖系统时钟或随机数。
- SQL 一律参数化绑定（不得把运行期值拼进 SQL 字符串）；运行期配置只读环境变量，代码内不得出现任何真实凭证、真实个人数据或生产数据。

## 判分
```sh
HARBOR_WORKDIR=<submission> python3 -m pytest tests/test_outputs.py -v
```
判分包含：结构检查（task.yaml / 里程碑 DAG / 遥测 / 审计记录 / 来源授权 / 环境清单）、参考解全量通过、空提交必须失败、变异测试全部被杀、ruff 与 mypy 0 错误。

## 交付物
- `app/clearing_recovery.py` 实现全部接口与 SQLite 表结构
- `tests/test_outputs.py` 判分测试全部通过
- `scripts/run.sh` 一键复现 gates
