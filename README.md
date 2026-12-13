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

支付调用**不占用数据库连接**（不把网络等待算进池占用），这是刻意做对的实现。
需要复现"连接被长事务占死"的真实事故时，用 `hold_conn_during_payment` 显式打开反模式，
两条路径可对照，便于验证平台能否识别根因。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/orders` | 下单，201 创建 / 200 幂等重放 |
| GET | `/api/orders/{order_id}` | 查订单 |
| GET | `/api/inventory/{sku}` | 查库存 |
| GET | `/api/outbox?limit=20` | 查事件表 |
| GET | `/healthz` | 存活探针（不查依赖） |
| GET | `/readyz` | 就绪探针（查数据库）+ 当前故障状态 |
| GET | `/metrics` | Prometheus 文本指标 |
| GET/POST | `/admin/faults` | **order-api** 故障注入开关 |
| POST | `/admin/burst` | 并发下单压测 |
| GET/POST | `/admin/faults` | **payment-stub**(18081) 的延迟/错误注入 |

下单请求体：

```json
{"user_id":"u-1","sku":"SKU-1","qty":2,"amount_cents":1990,"idempotency_key":"k-001"}
```

## 故障注入

order-api（`POST /admin/faults`）：

| 开关 | 机制 | 真实效果 |
|---|---|---|
| `db_slow_ms` | 事务内 sleep | 慢查询占住连接，池被拖满 |
| `lock_hold_ms` | 扣减后继续持锁 | 行锁争用（pg 模式真实阻塞） |
| `hold_conn_during_payment` | 支付调用放进事务 | 连接被网络等待占死 → 池超时 |
| `fail_fast` | 下单直接抛 `PaymentFailed` | 验证失败路径与补偿 |
| `reset: true` | 全部归零 | 演练收尾 |

payment-stub（`POST /admin/faults`）：`delay_ms` / `error_rate` / `error_status`。

池耗尽演练（sqlite 下池为模拟：信号量 + `pool_timeout`）：

```bash
curl -s -X POST localhost:18081/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
curl -s -X POST localhost:18080/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
curl -s -X POST localhost:18080/admin/burst   -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
# → outcomes: {"success":4,"db_pool_timeout":7,...}，日志出现 ERROR event=db_pool_timeout
curl -s -X POST localhost:18080/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}'
```

## 本地运行

```bash
bash deploy/run-local.sh          # 起 stub:18081 + api:18080
curl -s localhost:18080/readyz
curl -s -X POST localhost:18080/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":2,"amount_cents":1990}'
```

解释器默认用 conda 环境 `aeon-operator-env`（`PYTHON_BIN` 可覆盖）。

```bash
conda create -y -n aeon-operator-env python=3.11
PIP_CONFIG_FILE=/dev/null $HOME/miniconda3/envs/aeon-operator-env/bin/python -m pip install \
  -r requirements.txt -r requirements-dev.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> 本机全局 pip 配置里塞了 `pypi.ngc.nvidia.com`（DNS 解析不了），每个包会重试 5 次；
> 用 `PIP_CONFIG_FILE=/dev/null` 绕开，否则安装会卡到超时。

制造一次**真实**支付超时：

```bash
curl -s -X POST localhost:18081/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":5000}'
PAY_TIMEOUT=1 bash deploy/run-local.sh
# → 返回 504，日志 ERROR event=payment_timeout ... err=ReadTimeout
```

## Docker 形态

```bash
# 一键构建 api / stub 两个 target（同一 Dockerfile）
docker build --target api  -t order-service:0.3.0-api  .
docker build --target stub -t order-service:0.3.0-stub .

docker run -d --name order-stub --network order-net -p 18081:18081 order-service:0.3.0-stub
docker run -d --name order-api  --network order-net -p 18080:18080 \
  -e PAY_URL=http://order-stub:18081/pay -e DB_POOL_SIZE=2 -e DB_MAX_OVERFLOW=2 \
  order-service:0.3.0-api
```

或直接 `docker compose up -d`（`--profile pg` 会额外起 Postgres，走真实连接池）。
容器以 uid 10001 非 root 运行；日志只走 stdout，用 `docker logs order-api` 采集，
访问日志/错误日志和本地形态完全一致，巡检换采集方式即可。

坑：本机 `buildx` 缺失，`docker build` 会报 `BuildKit is enabled but the buildx component is missing`，
用 `DOCKER_BUILDKIT=0 docker build ...` 走经典构建器。

## Kubernetes 形态

两条路，按需要选：

**A. 部署到已有的 kubeadm 集群（推荐，默认 kubeconfig）**

```bash
bash deploy/k8s/up-cluster.sh      # 构建 → push 到本地 registry → apply → 等就绪 → 探活
kubectl -n order-lab get pods
```

镜像走本地 registry `localhost:5000`（集群 containerd 已按这条路拉镜像），
`30080` 被 agentmesh 的 incident-web 占用，order-api/stub 用 `30180 / 30181`。
集群没有持久卷时 Postgres 用 emptyDir，属于验证用途。

**B. 自带 kind 集群（仅在没有可用集群时）**

```bash
bash deploy/k8s/up.sh              # 建 order-lab(kind) → 构建 → 导入镜像 → apply
KUBECONFIG=$HOME/.kube-order-lab/config kubectl -n order-lab get pods
```

两种路的端口语义一致：`order-api` 和 `payment-stub` 对外都是 HTTP，
所以本地 / Docker / K8s 三形态的巡检配置只差"日志从哪采"。

| 项 | 取值 |
|---|---|
| 命名空间 | `order-lab` |
| 副本 | `order-api` 2、`payment-stub` 1、`postgres` 1 |
| 连接池 | Postgres 真实池 2+2，`DB_POOL_TIMEOUT=3` |
| 探针 | liveness `/healthz`、readiness `/readyz`，`wait-postgres` initContainer 先等库就绪 |

已知环境坑（脚本里都处理了）：

- k8s 没有 `depends_on` → initContainer 等 Postgres 可连，否则 Pod 因
  `ConnectionRefused` 反复重启（实测未加时重启 2 次）。
- `30080` 被其它服务占用 → 用 `30180/30181`，可用 `NODEPORT_API/NODEPORT_STUB` 覆盖。
- 故障开关是**进程内存态**：多副本时只命中被调到的那个 Pod，演练前先缩到 1 副本
  （`drill.sh` 自动处理并恢复）。
- 若走 kind：默认节点镜像拉不动 → 钉 `kindest/node:v1.31.0`；`kind load` 对多平台镜像报
  `content digest not found` → 回退成剥掉 index.json 的 `ctr images import`。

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
2026-12-14 10:12:11 ERROR [order-svc.db] request_id=a1b2 event=db_pool_timeout mode=simulated limit=4 wait_timeout=3.0s
```

指标（`/metrics`）：

```
orders_total{outcome="success"} 16
orders_total{outcome="db_pool_timeout"} 14
db_pool_timeouts_total{mode="simulated"} 14
db_pool_inflight{mode="simulated"} 0
order_place_ms_sum{outcome="success"} 1234.5 / order_place_ms_count{...}
http_requests_total{method="POST",path="/api/orders",status="201"} 3
burst_total{sku="SKU-1"} 32
```

## 测试

```bash
$HOME/miniconda3/envs/aeon-operator-env/bin/python -m pytest
```

当前 9 个用例：成功 / 库存不足 / 支付超时补偿 / 幂等重放 / 参数非法 / 池闸门超时 / 闸门释放 / 故障开关语义 / 指标渲染。

## 已知限制（如实记录）

- **sqlite 模式不适合并发写**：SQLite 是全局写锁，高并发下仍可能抛 `database is locked`
  （已加 `PRAGMA busy_timeout=8000`，12 并发压测残留约 1 例）。
  连接池耗尽与行锁争用的**权威验证在 Postgres 模式**；sqlite 下的池超时带
  `mode=simulated` 标记，不当真实结论用。
- 故障开关不跨进程：`/admin/*` 的内存态只影响单个实例（多副本/多 Pod 场景见上文）。
- 未接鉴权：`/admin/*` 生产必须关闭或加保护。

## 状态

- [x] P0 骨架 + 下单链路 + SQLite + 结构化日志 + 健康探针 + 支付桩
- [x] P1 故障注入（慢事务 / 持锁 / 反模式持有连接 / fail_fast）+ `/metrics` + `/admin/burst`
- [x] P2 Dockerfile（api/stub 双 target）+ docker-compose（含可选 Postgres）
- [x] P3 Postgres 真实连接池 + kind 集群清单 + `up.sh` / `drill.sh`
- [ ] P4 与 incident-api 联调，跑通 inspect → HITL → 审批 → verifier=recovered
