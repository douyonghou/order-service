# order-service

一个**能真实产生故障**的下单服务，用于给 agentmesh-incident-api 之类的事故响应平台提供真实目标：
真实日志、真实下游超时、真实连接池耗尽，而不是预制台词。

同一份代码可跑在 **本地 / Docker / Kubernetes(kind)** 三种形态，只靠环境变量切换。

## 链路

```
POST /api/orders
  → 参数校验
  → 幂等键查重（命中直接回原单，不重复扣款）
  → 事务内扣库存 + 落单 + 写 outbox(order.created)
  → HTTP 调 payment-stub（PAY_TIMEOUT 秒超时）
      ├─ 超时/5xx/不可达 → 回补库存 + 订单置 failed + outbox(order.failed)，抛领域异常
      └─ 成功 → 事务内 mark_paid + outbox(order.paid)
```

支付调用**不占用数据库连接**（不把网络等待算进池占用），这一点是刻意的正确实现；
需要复现"连接被长事务占死"的场景时，由故障注入显式开启，便于对照。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/orders` | 下单，201 创建 / 200 幂等重放 |
| GET | `/api/orders/{order_id}` | 查订单 |
| GET | `/api/inventory/{sku}` | 查库存 |
| GET | `/api/outbox?limit=20` | 查事件表 |
| GET | `/healthz` | 存活探针（不查依赖） |
| GET | `/readyz` | 就绪探针（查数据库） |
| GET/POST | `/admin/faults` | **payment-stub** 的故障注入开关 |

下单请求体：

```json
{"user_id":"u-1","sku":"SKU-1","qty":2,"amount_cents":1990,"idempotency_key":"k-001"}
```

## 本地运行

```bash
bash deploy/run-local.sh          # 起 stub:18081 + api:18080
curl -s localhost:18080/readyz
curl -s -X POST localhost:18080/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":2,"amount_cents":1990}'
```

制造一次**真实**的支付超时：

```bash
curl -s -X POST localhost:18081/admin/faults -H 'Content-Type: application/json' \
  -d '{"delay_ms":5000}'                       # stub 变慢
PAY_TIMEOUT=1 bash deploy/run-local.sh        # 上游只等 1s → 真超时
curl -s -X POST localhost:18080/api/orders ... # 返回 504，日志出现 ERROR payment_timeout
curl -s -X POST localhost:18081/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```

## 配置

全部走环境变量，见 `deploy/env.example`。关键项：

| 变量 | 默认 | 含义 |
|---|---|---|
| `DB_URL` | sqlite 文件 | 切 Postgres 只需换成 `postgresql+asyncpg://...` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT` | 5 / 5 / 3 | pg 下是真实上限；sqlite 下按同参数模拟 |
| `PAY_URL` / `PAY_TIMEOUT` | `:18081/pay` / 3s | 下游超时的直接来源 |
| `LOG_LEVEL` / `LOG_ACCESS` | INFO / 1 | 日志级别与访问日志开关 |

日志格式（单行 key=value，`ERROR` 大写，可被事故巡检的 `ERROR_PATTERNS` 直接命中）：

```
2026-12-14 10:12:05 INFO  [order-svc.place_order] request_id=a1b2 event=order_created order_id=ord-... sku=SKU-1 qty=2 remaining=98
2026-12-14 10:12:10 ERROR [order-svc.payment] request_id=a1b2 event=payment_timeout order_id=ord-... sku=SKU-1 timeout=3.0s err=ReadTimeout
```

## 测试

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## 状态

- [x] P0 骨架 + 下单链路 + SQLite + 结构化日志 + 健康探针 + 支付桩
- [ ] P1 故障注入（db_slow / 池耗尽 / 行锁争用）+ `/metrics` + burst
- [ ] P2 Dockerfile + docker-compose
- [ ] P3 Postgres + k8s(kind) 清单与 up.sh
- [ ] P4 与 incident-api 联调，跑通 inspect → HITL → 审批 → verifier=recovered
