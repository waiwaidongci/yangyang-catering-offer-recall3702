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

## 同车拼团餐动作

| 动作 | 用途 |
| --- | --- |
| `publish-carpool-menu` | 发布带版本的拼车菜单（区县、餐标、人份单价、窗口、active） |
| `get-carpool-menu` | 读取菜单当前或指定版本 |
| `publish-carpool-stock` | 发布某菜单某配送日的共用人份余量 |
| `publish-carpool-trip` | 建立车次（同供应商+同日+同区县唯一，固定车费） |
| `read-carpool-trip` | 读取车次概况、已锁单数与待拼数 |
| `register-carpool-inquiry` | 登记或改写仍 open 的待拼询价单 |
| `get-carpool-inquiry` | 读取询价单状态 |
| `recommend-carpool` | 推荐能上车的最多单数、菜单与车费分摊，返回 `quote_fingerprint` |
| `lock-carpool-order` | 凭仍有效的指纹锁单并扣共用余量（可重放、幂等） |
| `get-carpool-order` | 读取单个锁单 |
| `read-carpool` | 回读同车各锁单菜单、餐费、运费及待拼单号 |

写动作（发布、登记、锁单）支持 `Idempotency-Key`；`recommend-carpool`、各读取与
`read-carpool` 为易失动作，即使带键也始终重读最新状态。锁单请求里的
`quote_fingerprint` 必须等于最近一次 `recommend-carpool` 返回值，否则返回 422 并提示
重新询价。
