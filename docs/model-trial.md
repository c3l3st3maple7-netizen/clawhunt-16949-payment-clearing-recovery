# 模型试做记录 · #16949

- **目的**：交付前验证 `instruction.md` 足以让模型从零实现任务并通过判分（AC5）。
- **试做模型**：`claude`（任务作者同系列模型；在隔离目录 `.trial-16949/` 中仅依据 `instruction.md` 与 `starter/` 桩重新实现，不参考 `solution/` 代码）。
- **试做时间**：2026-12-26T13:25:00Z（UTC）。
- **环境**：Python 3.12.16 · sqlite3 · 无网络（pytest 夹具禁用 socket）。
- **输入**：`instruction.md`（11,283 字符）+ `starter/app/*`（192 字符）；估算 `tokens_in = ceil(chars/4) = 2869`。
- **产出**：`.trial-16949/app/clearing_recovery.py`（321 行，14,783 字符）；估算 `tokens_out = ceil(chars/4) = 3696`。
- **判分（全量）**：`HARBOR_WORKDIR=.trial-16949 python3 -m pytest tests/test_outputs.py` → **49 passed in 0.24s**（exit 0，耗时 0.5 秒）。
- **结论**：`instruction.md` 中的 21 个公共符号、4 张表列、三类异常基类、5 类诊断码与边界（600s 含等号、DISPUTED 排除）、`recover` 固定顺序（重复单 → 孤儿 → 重判金额不符 → 停滞重排/死信 → 补建结算单）、退避公式与封顶、游标单调与 `reconcile` 八字段计数足以复现判分行为；无需查看参考解。
- **对抗性 QA 暴露的题面缺口（已在试做前修复）**：初版题面未列 `init_db`/`insert_payment`/`insert_settlement`/`get_checkpoint`/`advance_checkpoint`/`InvalidArgument`/数据结构/常量/表结构/日志 action，且与判分异常类型不一致 —— 见 `docs/PROVENANCE.md`。
- **局限**：不是第三方盲测模型；tokens 为字符数估算（未接真实分词器）。
