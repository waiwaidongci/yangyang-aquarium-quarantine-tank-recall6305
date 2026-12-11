# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

异常交接簿与复核票的动作（`record-patrol-sheet`、`find-handover-case`、
`list-open-review-cases`、`handover-ledger-history`、`open-review-batch`、
`inspect-review-batch`、`inspect-review-ticket`、`redeem-review-ticket`、
`amend-review-batch`）走同一条 POST 路由和同一套错误码：整批无稳健票样时
`open-review-batch` 返回 200 且 `status` 为 `cannot_issue`，不写批号；参数非法为
422，引用不存在的案号、批号、票号为 404，状态冲突（如已停发批次再兑票）为 409。
