# yangyang-catering-offer-recall

多路召回与履约认证。服务接收团餐报价相关操作，输出实时地区与停售过滤后的接单候选。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 目录结构

```text
├── service/              可通过命令行或 HTTP 调用的 Python 服务
│   ├── __main__.py       python -m service 的启动入口
│   ├── application.py    分派业务动作，在事务中处理幂等回执和审计记录
│   ├── storage.py        管理 SQLite 连接、建表和事务
│   ├── http_api.py       接收 HTTP 请求并返回业务动作的执行结果
│   └── domain/           团餐报价的业务规则与数据操作
│       ├── recall.py     筛选可履约的团餐报价，记录排除原因
│       ├── carpool.py    同车拼团餐：共用菜单余量、车费分摊、锁单与回读
│       └── workflow.py   将业务动作名称映射到对应的处理函数
├── fixtures/             存放场景回放所需的 JSON 数据
│   ├── demo.json         按执行顺序列出演示动作、输入和预期结果
│   └── carpool-demo.json 同车拼团餐的发布、登记与推荐回放
├── tests/                验证业务规则、HTTP 接口和场景回放
├── docs/                 HTTP 接口与运行维护说明，含业务场景示例
├── DOMAIN.md             说明业务背景、规则和边界条件
├── Dockerfile            构建 Python 服务镜像
├── compose.yaml          配置服务端口、数据库卷和健康检查
└── examples/             可直接发给本地服务的 HTTP 请求示例
```

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19406，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)、[业务演示](docs/SCENARIO.md)与[同车拼团餐规则](docs/CARPOOL.md)。
