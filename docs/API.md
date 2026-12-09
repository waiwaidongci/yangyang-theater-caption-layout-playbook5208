# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |
| GET | /v1/closings/{closing_id}/summary | 闭场汇总（总单、已办结、待处理、派工数），可选 `?version=N` |
| GET | /v1/closings/{closing_id}/night-shift | 闭场夜班清单（改判单，不含失权原文） |
| GET | /v1/closings/{closing_id}/dispatches | 闭场派工记录，可选 `?ticket_id=`、`?status=` |

`/v1/closings/{id}` 与 `/v1/closing/{id}/...` 是上述路由的等价简写。闭场汇总
能力的动作契约、计数口径与幂等/旧版规则见 [闭场移交汇总](CLOSING.md)。

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。闭场汇总本身按闭场号与状态摘要做领域级幂等：
重跑同一闭场复用同一版本，失败回滚后仍可读到上一版。
