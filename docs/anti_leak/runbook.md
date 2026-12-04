# 防泄漏运行手册

适用：nunchaku 远端服务的阴影上线、强制拦截、回滚与日常审计。
关联：[技术方案](./README.md)、[实施计划](./implementation-plan.md)、[测试用例](./test-cases.md)。

## 1. 开关一览

| 配置 | 取值 | 说明 |
|---|---|---|
| `execution` | `engine` / `native` | 确定性 Skill 用 `native`，源码不进模型上下文 |
| `output_policy` | `none` / `with_input` / `any` | 咨询类服务用 `with_input`；文档生成类用 `any` |
| `output_extensions` | 数组或 `null` | 不在列表内的产物直接丢弃 |
| `leak_guard.mode` | `off` / `shadow` / `enforce` | 上线前必须经过 `shadow` |
| `leak_guard.*` | 整数阈值 | `strong_ids` / `total_ids` / `shingles` / `config_values` |
| `leak_guard.public_terms` | 数组 | 愿意公开的字段与术语，未填按私有处理 |

示例：

```json
"output_policy": "with_input",
"output_extensions": [".md"],
"leak_guard": {
  "mode": "shadow",
  "strong_ids": 2,
  "total_ids": 4,
  "shingles": 2,
  "config_values": 3,
  "public_terms": ["ts_input", "ts_result", "trust_score"]
}
```

## 2. 上线前检查

- [ ] `python tests/test_leak_cases.py` 通过；
- [ ] `python tests/test_leakguard.py`、`test_core.py` 通过（忽略本机符号链接权限导致的环境错误）；
- [ ] 私有 Skill 目录对服务进程只读，属主为部署用户；
- [ ] `SKILL.md` 不含算法、权重、阈值；native 入口存在；
- [ ] `.nunchaku/logs` 可写，dashboard 与网关指向同一个 `services.json`；
- [ ] 已准备一份正常任务集（≥20 条）用于误杀统计。

## 3. 影子模式（建议 1–2 周）

1. 将目标服务设为 `"mode": "shadow"`，重启服务。
2. 正常流量运行；每次命中会写 `.nunchaku/logs/audit.jsonl`（`action: "shadow"`），并在 dashboard「防泄漏审计」的“影子命中”列累计。
3. 每天抽样：
   - 影子命中里有多少是正常任务（误杀）；
   - 正常回答里是否仍有源码、标识符、权重（漏放）。
4. 调整：
   - 误杀集中在公开字段 → 加入 `public_terms`；
   - 误杀集中在常见词 → 提高 `strong_ids` / `total_ids`；
   - 漏放 → 降低阈值，但先确认不是纯语义改写（那是已知残留）。
5. 每次调整后重跑 `test_leak_cases.py` 与留出集，记录通过率变化。

退出条件：连续 5 个工作日，正常任务拦截率 <1%，且没有新的漏放形态。

## 4. 切换到强制

1. 先切一个服务或 10% 流量：
   ```json
   "leak_guard": {"mode": "enforce", ...}
   ```
2. 观察 2 个工作日：
   - dashboard 的“拦截”列；
   - 网关 429 / 冷却触发；
   - 用户投诉与支持工单。
3. 无异常后全量；保留 `shadow` 作为快速回退档。

## 5. 回滚

| 现象 | 操作 |
|---|---|
| 误杀明显 | `leak_guard.mode` 改为 `shadow`（保留审计），或 `off` |
| 服务行为异常 | `execution` 改回 `engine` |
| Skill 被篡改 | 停服务，从 baseline 快照恢复，检查 OS 用户权限 |
| 网关限流误伤 | 临时重启网关清除内存计数 |

回滚不需要改代码，只需改 `services.json` 并重启对应服务。回滚后记录时间、操作人、触发原因。

## 6. 审计与告警

- 文件：`.nunchaku/logs/audit.jsonl`，上限 256 KB / 200 行，自动轮转。
- 字段：`at`、`service`、`key_id`、`action`（`blocked` / `shadow`）、`redacted`、`blocked_files`、`changed_files`、`deleted_files`；**不含任何原文**。
- 限流：同一 key 1 小时内 3 次拦截后冷却 10 分钟；冷却期内请求直接失败。
- dashboard：只展示计数与时间，不展示命中内容；不要把原文手工补进日志。

## 7. 常见问题

| 现象 | 处理 |
|---|---|
| 正常回答被删句 | 检查 `public_terms`，或提高 `strong_ids` / `total_ids` |
| 英文改写仍泄漏 | 已知残留；靠限流与合同条款，内容规则无法覆盖 |
| docx 夹带被漏 | 确认走 `extract_text`；只对 `.docx/.xlsx/.pptx` 解包 |
| PDF 未扫描 | 当前按不可判定处理；需要时限制产物类型 |
| Windows 只读无效 | 只读属性不是安全边界，必须做 OS 用户隔离 |
| 审计面板为空 | 确认网关与 dashboard 的 `services.json` 路径一致 |

## 8. 演练记录模板

```
日期 | 服务 | 操作（shadow/enforce/rollback） | 结果 | 回滚耗时 | 操作人 | 备注
```

每次强制切换前做一次回滚演练；记录在案，M3 验收时签字。
