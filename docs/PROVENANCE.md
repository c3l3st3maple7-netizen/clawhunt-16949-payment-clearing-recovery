# 可追溯性 / Provenance · #16949

| 项 | 内容 |
|---|---|
| 任务 ID | 16949 |
| 标题 | 支付清结算批处理故障诊断与恢复：停滞交易定位、有界退避重排、结算单修复与断点续跑 |
| 类型 / 领域 | 故障诊断与恢复 · 支付清结算 · expert · Ultra Long Horizon（估算 18h / 72h 窗口） |
| 作者 | maple-api（原创，2026-12-24 初版；2026-12-26 第三方对抗性 QA 加固） |
| 初版位置 | 本地 PoC `bids-20261224/16949`（归档，不改动） |
| 加固版本 | `poc-16949`（本仓库，公开 GitHub 仓库交付） |
| 构造方式 | 依据题面规格从零编写参考解、判分测试、变异体、遥测回放与审计记录；未使用任何第三方代码、题面或数据集 |
| 外部素材 | 无。所有批次、交易、商户、结算单与时间戳均为测试内联生成的虚构夹具 |
| 真实数据 / 凭证 / 隐私 | 无（审计脚本对凭证形态、夹具字面量与 PII 做静态扫描，0 命中） |
| 运行期依赖 | Python 3.12 标准库 + sqlite3（PSF License / Public Domain） |
| 判分工具依赖 | pytest、ruff、mypy、PyYAML（MIT 系许可，仅开发/判分） |
| 授权 | 见根目录 `LICENSE` 与 `docs/SOURCES.md`：允许买方用于 AI 模型训练与评测、改写加工与再分发 |
| 复现产物 | `docs/test-results.txt`（`sh scripts/run.sh` 原样输出，绝对路径已脱敏）、`docs/mutation_report.json`、`docs/run-telemetry.jsonl`、`docs/audit_record.json` |
| 提交历史 | 公开仓库 `clawhunt-16949-payment-clearing-recovery` 的 Git 提交保留每一步构造记录 |

## 对抗性 QA 加固记录（2026-12-26）

| # | 发现 | 处置 |
|---|---|---|
| 1 | `instruction.md` 只写 6 条目标，未列公共 API/常量/表结构/异常/日志 action（`init_db`、`insert_payment`、`insert_settlement`、`get_checkpoint`、`advance_checkpoint`、`InvalidArgument`、`Issue`/`RecoveryReport`/`Payment`、`STUCK_TIMEOUT_SEC` 等），且写 “limit<=0 抛 ValueError” 而判分要求 `InvalidArgument` → 仅依据题面的模型会漏实现 | 重写 `instruction.md`：逐字列全 21 个公共符号、4 张表列、异常基类、5 类诊断码与 `recover` 固定处理顺序、`recovery_log` 的 action/code 常量、幂等与批次存在性定义；`test_instruction_documents_public_api` 每次 gate 复核 |
| 2 | `diagnose` 的有效结算单查询只按 `payment_id` 过滤（`reconcile` 却按批次统计）→ 跨批次结算单会掩盖 `MISSING_SETTLEMENT` 且与对账口径不一致 | `_active_settlements` 增加 `batch_id` 条件，统一“同批次有效结算单”定义；补 `test_diagnose_batch_isolation` |
| 3 | `recover` 对同时命中 `DUPLICATE_SETTLEMENT` 与 `AMOUNT_MISMATCH` 的交易按作废前的诊断快照一律置 `DISPUTED`，即使作废金额不符的重复单后剩余有效结算单金额一致 | 改为作废重复单后**重新判断剩余有效结算单**金额；补 `test_recover_duplicate_void_leaves_matching_amount_not_disputed` 与 `test_recover_duplicate_void_kept_mismatch_disputed` |
| 4 | `insert_payment` 用 `isinstance(x, int)` 校验金额/attempts 会接受 `bool`（`True == 1`）；`limit`/`max_attempts`/`stuck_timeout_sec` 同样接受 `bool` | 全部显式拒绝 `bool`（`_is_positive_int` / `_is_non_negative_int`），补参数化非法值用例（`test_insert_payment_validation`、`test_resume_unknown_batch_and_bad_limit`、`test_recover_invalid_max_attempts`） |
| 5 | `insert_settlement` 没有任何输入校验（空 ID / 未知状态 / 非正金额 / bool 金额） | 增加 `InvalidArgument` 校验；补 `test_insert_settlement_validation` |
| 6 | `recover` / `advance_checkpoint` 中途异常不回滚，半完成写入会留在连接事务上 | `try/except: conn.rollback(); raise`，保证事务原子性（题面目标 6） |
| 7 | `advance_checkpoint` 未校验空 `batch_id` | 补 `InvalidArgument`；补 `test_checkpoint_invalid_arguments` |
| 8 | 判分测试仅 19 条、变异仅 3 个、审计记录 `pending`、无模型试做 / 反作弊审计 / 环境清单 / 许可 / 依赖图 / 遥测 / CI，空提交失败比例 14/19 | 扩充为 **49 条测试**（11 条包级 + 38 条行为/边界/对抗）、**15 个语义变异体**全部被杀、空提交 38 failed / 11 passed（exit 1）、补全 `environment/`、`LICENSE`、`docs/{model-trial,anti-cheat-audit,dag}.md`、`docs/run-telemetry.jsonl`、`.github/workflows/ci.yml`，完成洁净室模型试做与 6 项反作弊审计 |
