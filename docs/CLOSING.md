# 闭场移交汇总（引座台 → 夜班）

闭场后，引座台按**闭场号**把本场问题单移交给夜班。字幕服务在既有动作事务、
审计与 WAL 存储上新增 `closing` 领域模块，产出可按闭场号复查的汇总、夜班清单
和派工记录。标准场景夹具为 [`fixtures/closing.json`](../fixtures/closing.json)，
对应闭场号 `BC-20261209-EVE`。

## 业务规则与计数口径

一次闭场交接包含 **48 份问题单**，其中 **12 份失权单**（`kind="forfeiture"`），
引座台导出时仅 **36 份原文可读**（36 份普通问题单）；12 份失权单原文封存
（`readable=false`），导出只带案件元数据。

汇总入口返回四个数：

| 字段 | 含义 | 标准夹具取值 |
| --- | --- | --- |
| `total`（`总单`） | 闭场号下全部问题单，含不可读与失权单，**不得按可读子集缩减** | 48 |
| `completed`（`已办结`） | 闭场截止时仍有效的办结数；被改判规则打回的复核办结单不计入 | 31 |
| `pending`（`待处理`） | `total - completed`，含原始待处理与被打回的改判单 | 17 |
| `dispatched`（`派工数`） | 该闭场下派工记录（派工单）条数 | 2 |

恒等式：`completed + pending == total`。响应同时给出 `counts` 嵌套对象与
`total_count/completed_count/pending_count/dispatch_count` 别名。

改判（进入夜班清单）规则，仅适用于失权单，满足任一触发条件即入单：

1. `permission="restored"`：权限恢复（`restore-closing-permission` 或导入时声明）；
2. 回执在闭场时刻前过期：`receipt_expired=true`，或
   `receipt_expires_at <= closed_at`。

标准夹具中：

- `FS-01..FS-05`：最后复核办结、状态 completed，但回执 `202612092000` 早于闭场
  刻度 `202612092200` → 5 张改判单，从已办结重分类到待处理；
- `FS-06..FS-08`：复核办结且回执次日才到期 → 保持已办结，不进夜班清单；
- `FS-09..FS-11`：待处理、封存、无过期回执 → 初始不入清单，权限恢复后入单；
- `FS-12`：待处理且回执已过期 → 直接入清单。

因此首次汇总夜班清单为 6 张：`FS-01..FS-05、FS-12`。对 `FS-09..FS-11` 执行
权限恢复后清单为 9 张；全部 12 张失权单恢复权限后清单为 12 张。

## 脱敏边界

失权单原文（`content`/`text`/`original`/`原文`）可以随交接导入并留在
`closing_tickets.content` 供内部追溯，但**任何汇总、夜班清单、派工视图的投影
都不含原文字段**；汇总响应的 `redaction.forfeiture_original_included` 恒为
`false`。测试 `tests/test_closing.py` 用唯一密语串扫描全部出口验证不泄漏。

## 入口

### HTTP（与既有 `/v1/actions` 同一服务、同一错误契约）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/actions/build-closing-summary` | 提交交接清单（可含 `tickets`/`dispatches`）并发布汇总；只传 `{"closing_id":...}` 则按已入库状态重算 |
| POST | `/v1/actions/get-closing-summary` | 按闭场号取当前汇总；可选 `version` 取历史版本 |
| POST | `/v1/actions/list-night-shift` | 夜班清单（改判单，仅元数据与触发原因、派工链接） |
| POST | `/v1/actions/dispatch-closing-ticket` | 为问题单（通常是夜班改判单）建派工单 |
| POST | `/v1/actions/list-closing-dispatches` | 按闭场号查派工，可过滤 `ticket_id`、`status` |
| POST | `/v1/actions/restore-closing-permission` | 登记权限恢复，缺省恢复该闭场全部受限失权单 |
| GET | `/v1/closings/{closing_id}/summary` | 同上取当前汇总（也支持 `/v1/closing/{id}/summary` 与裸 `/v1/closings/{id}`，`?version=N`） |
| GET | `/v1/closings/{closing_id}/night-shift` | 夜班清单 |
| GET | `/v1/closings/{closing_id}/dispatches` | 派工列表，支持 `?ticket_id=`、`?status=` |

动作别名（同一实现）：`generate-closing-summary`、`compile-closing-summary`、
`publish-closing-summary`、`create-closing-summary`、`closing-summary`、
`read-closing-summary`、`query-closing-summary`、`ingest-closing-handover`、
`import-closing-handover`、`night-shift-list`、`list-closing-night-shift`、
`list-night-shift-tickets`、`dispatch-ticket`、`assign-night-shift-ticket`、
`list-ticket-dispatches`、`list-dispatch-orders`、`restore-closing-access`、
`restore-ticket-permission` 等；`GET /v1/actions` 可列出全部 52 个动作。

错误码沿用全局契约：闭场/汇总不存在为 404 `closing_unknown` /
`closing_summary_unknown` / `closing_version_unknown`；工单不存在为 404
`closing_ticket_unknown`；派工号复用给不同对象为 409 `dispatch_conflict`；
输入形状非法为 422 `invalid_action_input`；HTTP 查询参数非法为 400
`invalid_closing_request`。

### CLI

```sh
# 用标准夹具在全新库生成闭场汇总（冷启动约 0.06s，远低于 5s 要求）
python3 -m service --db state/closing.sqlite3 build-closing-summary \
  --input fixtures/closing.json

# 按闭场号查汇总 / 夜班清单 / 派工
python3 -m service --db state/closing.sqlite3 get-closing-summary \
  --json '{"closing_id":"BC-20261209-EVE"}'
python3 -m service --db state/closing.sqlite3 list-night-shift \
  --json '{"closing_id":"BC-20261209-EVE"}'
python3 -m service --db state/closing.sqlite3 list-closing-dispatches \
  --json '{"closing_id":"BC-20261209-EVE"}'

# 权限恢复与派工
python3 -m service --db state/closing.sqlite3 restore-closing-permission \
  --json '{"closing_id":"BC-20261209-EVE","ticket_ids":["FS-09","FS-10","FS-11"]}'
python3 -m service --db state/closing.sqlite3 dispatch-closing-ticket \
  --json '{"closing_id":"BC-20261209-EVE","ticket_id":"FS-03","crew":"夜班三组","dispatch_id":"DP-03"}'
```

## 幂等与旧版保留

- 汇总按 `(closing_id, version)` 存不可变版本，`closing_batches.current_version`
  指向当前有效版本。
- 重跑同一闭场且业务状态（工单字段、触发条件、派工）摘要不变时，直接复用当前
  版本，响应 `replayed=true`，**不新增第二份汇总**；同一派工号+同一指派重复提交
  也幂等返回。
- 任何动作都在 `Application` 的单一写事务内提交；校验失败或写库异常整体回滚，
  当前版本指针不动，因此**失败后入口仍返回上一版汇总**。状态确实变化（权限恢复、
  新派工、新数据）才递增版本；历史版本可用 `version` 复查。

## 性能

计数全部由 SQLite 聚合与单次组装完成，闭场工单上限 1000、请求体仍受 256 KiB
约束。`tests/test_closing.py` 对 48 份标准夹具和 1000 份压测批次断言入口耗时
小于 5 秒；本机实测 CLI 冷启动构建约 0.06 秒。

## 测试

```sh
python3 -m unittest tests.test_closing -v
python3 -m pytest tests/test_closing.py -q
```

全部既有 79 个测试与新增 17 个闭场测试共 96 个通过（`python3 -m unittest` 与
`pytest` 均验证）。
