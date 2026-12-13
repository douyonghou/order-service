# order-lab 故障演练手册

本手册所有命令只作用于 `order-lab`**&#x20;命名空间**，用于给 agentmesh-incident-api 制造可被巡检检出的真实异常。

每条演练都遵循同一节奏：**注入 → 触发业务 → 确认日志出现 ERROR → 复位**。

## 环境



| 项            | 值                                                                                  |
| ------------ | ---------------------------------------------------------------------------------- |
| 集群           | 本机 kubeadm（`kubernetes-admin@kubernetes`，v1.28.15，containerd 2.2.1）                |
| 命名空间         | `order-lab`                                                                        |
| order-api    | NodePort `172.27.222.44:30180`，Pod 标签 `app=order-api`                              |
| payment-stub | NodePort `172.27.222.44:30181`，Pod 标签 `app=payment-stub`                           |
| Postgres     | ClusterIP `postgres:5432`，`DB_POOL_SIZE=2` `DB_MAX_OVERFLOW=2` `DB_POOL_TIMEOUT=3` |
| 采集方式         | `kubectl logs -n order-lab -l app=order-api`                                       |



```
API=http://172.27.222.44:30180
PAY=http://172.27.222.44:30181
NS=order-lab
```

## 前置：先缩到 1 副本

故障开关是**进程内存态**，2 副本时只有被调到的那个 Pod 生效；平台采集又只读**第一个**匹配 Pod。

不缩副本会出现 "日志里有 ERROR，但巡检读不到" 的假阴性。



```
kubectl -n $NS scale deploy/order-api --replicas=1
kubectl -n $NS rollout status deploy/order-api --timeout=120s

# 确认端点就绪（应回 backend=postgres pool_mode=real）
curl -s $API/readyz
```

演练结束恢复：



```
kubectl -n $NS scale deploy/order-api --replicas=2
```



***

## ① 支付下游变慢 → 上游超时（504）

**注入**



```
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":5000}'
```

**触发**



```
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990}'
```

**期望**：约 3s 后返回 `504`，库存被回补。



```
kubectl -n $NS logs -l app=order-api --tail=20 | grep ERROR
```



```
ERROR [order-svc.payment]  event=payment_timeout order_id=... timeout=3.0s err=ReadTimeout
ERROR [order-svc.api]      method=POST path=/api/orders status=504 upstream_failure
```

**复位**



```
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```



***

## ② 真实连接池耗尽（429 + QueuePool 打满）

这是最贴近 "真事故" 的一条：支付网络等待发生在事务内（反模式），连接被占死，Postgres 真实池打满。

**注入**



```
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
```

**触发**



```
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
```

**期望**：约 8–10s 完成，结果形如 `{"success":5,"db_pool_timeout":7}`。



```
kubectl -n $NS logs -l app=order-api --tail=50 | grep db_pool_timeout
curl -s $API/metrics | grep -E 'db_pool_timeouts_total|db_pool_inflight|orders_total'
```



```
ERROR [order-svc.db] event=db_pool_timeout mode=real limit=4 wait_timeout=3.0s
  cause=QueuePool limit of size 2 overflow 2 reached, connection timed out, timeout 3.00
```

指标应出现 `db_pool_timeouts_total{mode="real"}` 与 `orders_total{outcome="db_pool_timeout"}`。

`limit=4` = `DB_POOL_SIZE 2 + DB_MAX_OVERFLOW 2`，`mode=real` 表示真池（不是 sqlite 下的模拟）。

**复位**



```
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}'
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```



***

## ③ 慢事务（连接被自己 sleep 占住）

**注入并触发**



```
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"db_slow_ms":2500}'
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
```

**期望**：单请求耗时 ≥2.5s，并发超过池上限后同样出现 `db_pool_timeout`。



```
kubectl -n $NS logs -l app=order-api --tail=30 | grep -E 'db_slow_injected|db_pool_timeout'
curl -s $API/metrics | grep order_place_ms_sum
```

**复位**：`{"reset":true}`



***

## ④ 行锁争用（持有行锁到提交前）

**注入并触发**



```
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"lock_hold_ms":3000}'
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":6,"concurrency":6}'
```

**期望**：同一 SKU 的并发扣减在锁上排队，整体耗时显著拉长；日志出现 `event=lock_hold_injected`。

Postgres 侧可另开一窗观察等待：



```
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders \
  -c "select pid, wait_event_type, wait_event, state, query from pg_stat_activity where datname='orders';"
```

**复位**：`{"reset":true}`



***

## ⑤ 让订单直接失败（验证补偿链路）

**注入**



```
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"fail_fast":true}'
```

**触发前先记库存，触发后再比一次**



```
curl -s $API/api/inventory/SKU-2
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-2","qty":1,"amount_cents":100}'
curl -s $API/api/inventory/SKU-2
```

**期望**：返回 `502`，两次库存**相同**（补偿回补成功）。



```
kubectl -n $NS logs -l app=order-api --tail=20 | grep -E 'forced_failure|status=502'
```

**复位**：`{"reset":true}`



***

## ⑥ 幂等重放（不该重复扣库存）



```
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990,"idempotency_key":"k-001"}'
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990,"idempotency_key":"k-001"}'
```

**期望**：第一次 `201`，第二次 `200` 且 `duplicate=true`，`order_id` 相同，库存只扣一次。



***

## ⑦ 库存不足（业务异常，非故障注入）



```
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-2","qty":99999,"amount_cents":100}'
```

**期望**：`409`，响应含 `insufficient_stock available=<当前库存>`。



***

## ⑧ Pod 起不来（重启 / CrashLoop 类异常）

**注入**



```
kubectl -n $NS set env deploy/order-api \
  DB_URL=postgresql+asyncpg://order:wrongpass@postgres:5432/orders
kubectl -n $NS get pods -l app=order-api -w
```

**期望**：Pod `CrashLoopBackOff`，`RESTARTS` 持续上涨，日志里有 `ERROR ... Application startup failed`。

**复位**



```
kubectl -n $NS set env deploy/order-api \
  DB_URL=postgresql+asyncpg://order:order@postgres:5432/orders
kubectl -n $NS rollout status deploy/order-api --timeout=180s
```



***

## 闭环演练：从 504 到恢复（含真实数值）

演练不只是"把错误造出来"，要走完 **发现 → 定位 → 处置 → 验证 → 收尾** 才算闭环。
下面这条是实测过的完整链路（2026-12-14，`order-lab`，`PAY_TIMEOUT=3`）。

### 第 1 步：制造现象

```bash
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":5000}'
curl -s -o /tmp/a.json -w 'http=%{http_code} 耗时=%{time_total}s\n' -X POST $API/api/orders \
  -H 'Content-Type: application/json' -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990}'
```

实测输出：

```
http=504 耗时=3.261707s
{"error":"payment_timeout","message":"payment timeout after 3.0s",
 "detail":{"order_id":"ord-19545038afae","timeout":3.0},"request_id":"d5065c4cc5e1"}
```

### 第 2 步：定位（日志说了什么）

```bash
kubectl -n $NS logs -l app=order-api --tail=20 | grep ERROR
```

```
ERROR [order-svc.payment]    event=payment_timeout order_id=ord-... timeout=3.0s err=ReadTimeout
ERROR [order-svc.api]        method=POST path=/api/orders status=504 upstream_failure
```

判读：`err=ReadTimeout` + `timeout=3.0s` 说明**上游等满了自己的预算**，不是下游返回错误码（那会是 5xx/`PaymentFailed`）。
所以问题在"预算 vs 下游耗时"，两个方向可选：

| 方向 | 动作 | 适用 |
|---|---|---|
| A. 放宽上游预算 | 调大 `PAY_TIMEOUT` | 下游耗时属正常波动，且预算仍小于入口/网关超时 |
| B. 修下游 / 加熔断 | 优化支付方、降级、异步化 | 下游确实退化，放宽超时会把连接和线程一起拖死 |

### 第 3 步：处置（A 方案，调超时）

```bash
kubectl -n $NS set env deploy/order-api PAY_TIMEOUT=8
kubectl -n $NS rollout status deploy/order-api --timeout=150s
```

实测：`deployment.apps/order-api env updated` → `successfully rolled out`。

> **坑**：直接改 ConfigMap `order-config` **不会**让 Pod 生效——`envFrom` 只在容器创建时注入一次，
> 必须补一条 `kubectl -n $NS rollout restart deploy/order-api`。而 `kubectl set env` 改的是 Pod 模板，
> 会自动滚动更新，所以演练里用它更稳。

### 第 4 步：验证恢复（这就是"闭环"的判据）

```bash
curl -s -o /tmp/b.json -w 'http=%{http_code} 耗时=%{time_total}s\n' -X POST $API/api/orders \
  -H 'Content-Type: application/json' -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990}'
```

实测输出：

```
http=201 耗时=5.277548s
{"order":{"order_id":"ord-86669e619c98",...,"status":"paid","payment_ref":"pay-1db410103b"},...}
```

四条同时成立才算恢复：

1. 返回 `201`（不再是 504）
2. 耗时 ≈ 下游真实耗时（5.2s），说明是"等到了"而不是"提前失败"
3. `kubectl -n $NS logs -l app=order-api --tail=20 | grep -c ERROR` 不再增长
4. `/metrics` 里 `orders_total{outcome="success"}` 开始上涨，`payment_failed` 停住

```bash
curl -s $API/metrics | grep -E 'orders_total|order_place_ms'
kubectl -n $NS exec deploy/order-api -- env | grep PAY_TIMEOUT    # 确认配置真的进了进程
```

### 第 5 步：收尾（回到基线，别留状态）

```bash
kubectl -n $NS set env deploy/order-api PAY_TIMEOUT=3
kubectl -n $NS rollout status deploy/order-api --timeout=150s
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}'
kubectl -n $NS scale deploy/order-api --replicas=2
curl -s $API/readyz     # 应为 backend=postgres pool_mode=real，faults 全 0
```

### 顺带记一条：放宽超时不能无条件做

若同时开着 `hold_conn_during_payment`（支付在事务内），把 `PAY_TIMEOUT` 从 3s 调到 8s，
等于把连接被占用的时间也拉长 2.6 倍，池会更快打满。**正确解法是让支付不占连接**（默认路径就这么实现的），
超时预算只是兜底。这也是为什么 `db_pool_timeout` 那条演练要单独做——它证明的是"结构问题"，不是"参数问题"。

## 三种形态的查询命令

同一个服务的三种部署形态，查什么、用什么命令不一样。下面按 K8s / Docker / 本地进程分别列。

### K8s（order-lab）



```
NS=order-lab

# 总览：Pod、状态、重启次数、所在节点、IP
kubectl -n $NS get pods -o wide
kubectl -n $NS get pods --show-labels                    # 看标签（selector 依据）
kubectl -n $NS get deploy,svc,pods,cm -o wide             # 一次看全
kubectl -n $NS get all

# 按标签过滤（与服务注册时的 label_selector 一致）
kubectl -n $NS get pods -l app=order-api
kubectl -n $NS get pods -l app=order-api -o name
kubectl -n $NS get pods -l app=order-api -o jsonpath='{.items[*].status.podIP}'

# 日志（等价于平台采集做的事）
kubectl -n $NS logs -l app=order-api --tail=50
kubectl -n $NS logs -l app=order-api --tail=200 | grep -c ERROR     # ERROR 计数
kubectl -n $NS logs -l app=order-api -f                            # 实时跟
kubectl -n $NS logs -l app=order-api --previous --tail=30          # 上一个容器（崩溃后排障）
kubectl -n $NS logs deploy/order-api -c wait-postgres              # initContainer 日志

# 详情 / 事件（重启、探针失败、调度失败都在这）
kubectl -n $NS describe pod -l app=order-api
kubectl -n $NS describe deploy order-api
kubectl -n $NS get events --sort-by=.lastTimestamp | tail -15

# 运行状态
kubectl -n $NS get pods -l app=order-api \
  -o custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[0].ready,\
RESTARTS:.status.containerStatuses[0].restartCount,PHASE:.status.phase
kubectl -n $NS rollout status deploy/order-api
kubectl -n $NS top pod -l app=order-api       # 需要 metrics-server，没有会报 unavailable

# 服务暴露与连通性
kubectl -n $NS get svc -o wide
kubectl -n $NS get endpoints order-api
curl -s http://172.27.222.44:30180/readyz
curl -s http://172.27.222.44:30181/healthz
curl -s http://172.27.222.44:30180/metrics | head -20

# 进容器看现场
kubectl -n $NS exec -it deploy/order-api -- sh
kubectl -n $NS exec deploy/order-api -- env | grep -E 'DB_|PAY_|LOG_'
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders -c '\dt'
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders \
  -c "select sku,qty,reserved from inventory;"
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders \
  -c "select status,count(*) from orders group by status;"
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders \
  -c "select pid,wait_event_type,wait_event,state,query from pg_stat_activity where datname='orders';"

# 端口转发（不想用 NodePort 时）
kubectl -n $NS port-forward svc/order-api 18080:18080

# 配置与镜像
kubectl -n $NS get cm order-config -o yaml
kubectl -n $NS get deploy order-api -o jsonpath='{.spec.template.spec.containers[*].image}'
```

### Docker



```
# 容器列表 / 状态
docker ps                                        # 运行中
docker ps -a --filter name=order                  # 含已退出的
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'

# 日志（生产上等价于 kubectl logs）
docker logs order-api --tail 50
docker logs order-api --tail 200 2>&1 | grep -c ERROR
docker logs -f order-api
docker logs order-api --since 10m

# 详情：端口映射、IP、状态、健康检查、重启次数
docker inspect order-api | head -40
docker inspect --format '{{.State.Status}} {{.State.Health.Status}} restarts={{.RestartCount}}' order-api
docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' order-api
docker port order-api                           # 端口映射
docker stats --no-stream order-api              # CPU/内存/网络
docker top order-api                             # 容器内进程

# 进容器
docker exec -it order-api sh
docker exec order-api env | grep -E 'DB_|PAY_'
docker exec order-api python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:18080/readyz').read().decode())"

# 探活（从宿主访问映射端口）
curl -s localhost:18080/readyz
curl -s localhost:18081/healthz
curl -s localhost:18080/metrics | grep -E 'db_pool_timeouts_total|orders_total'

# compose 形态
docker compose ps
docker compose logs --tail=50 api
docker compose --profile pg ps                  # 带 Postgres 时
docker compose exec api sh
```

### 本地进程（conda 环境直跑）



```
# 进程：谁在跑、占哪个端口、被谁监听
ps -ef | grep -E 'uvicorn|payment_stub' | grep -v grep
pgrep -af 'uvicorn app.main:app'
pgrep -af 'payment_stub'
ss -lntp | grep -E '18080|18081'

# 日志（run-local.sh 把 stdout 落盘）
tail -f logs/order-api.log
tail -n 200 logs/order-api.log | grep -c ERROR
tail -n 200 logs/order-api.log | grep ERROR | tail -5
grep -c 'event=db_pool_timeout' logs/order-api.log

# 探活与指标
curl -s localhost:18080/readyz
curl -s localhost:18080/metrics | grep -E 'orders_total|db_pool'

# 进程详情与环境
ls -l /proc/$(pgrep -f 'uvicorn app.main:app' | head -1)/cwd
tr '\0' '\n' < /proc/$(pgrep -f 'uvicorn app.main:app' | head -1)/environ | grep -E 'DB_|PAY_'

# SQLite 现场（本地形态的库）
sqlite3 data/order.db '.tables'
sqlite3 data/order.db 'select sku,qty,reserved from inventory;'
sqlite3 data/order.db 'select status,count(*) from orders group by status;'
sqlite3 data/order.db 'PRAGMA journal_mode;'

# 收尾：停服务
pkill -f 'uvicorn app.main:app'
pkill -f 'payment_stub'
```

### 三种形态对照



| 关注点     | K8s                            | Docker                | 本地                      |
| ------- | ------------------------------ | --------------------- | ----------------------- |
| 进程 / 副本 | `kubectl get pods`             | `docker ps`           | `ps -ef` / `pgrep`      |
| 日志      | `kubectl logs`                 | `docker logs`         | `tail logs/*.log`       |
| 重启次数    | `RESTARTS` 列                   | `RestartCount`        | 无（进程退出即没了）              |
| 端口      | `get svc` / NodePort           | `docker port`         | `ss -lntp`              |
| 环境变量    | `exec -- env`                  | `exec env`            | `/proc/<pid>/environ`   |
| 数据库现场   | `exec deploy/postgres -- psql` | `exec order-pg psql`  | `sqlite3 data/order.db` |
| 连接池参数   | ConfigMap `order-config`       | compose `environment` | `deploy/env.example`    |

## 巡检检出须知



1. **只看日志尾部 200 行**。灌太多正常日志会把 ERROR 顶出窗口，演练后尽快巡检。

2. **只读第一个匹配 Pod**。多副本时务必先缩到 1，或把 `label_selector` 精确到某个 Pod 名。

3. **故障开关不会自动过期**。不复位就一直生效，会造成后续巡检持续报警。

4. ERROR 关键字命中规则：`ERROR / FATAL / panic / OOMKilled / Exception`。

5. 巡检入口：UI 的 "巡检" 按钮，或 `POST /api/inspect {"service_id":"<svc-id>"}`。

## 一键模板



```
#!/usr/bin/env bash
set -euo pipefail
API=http://172.27.222.44:30180
PAY=http://172.27.222.44:30181
NS=order-lab

kubectl -n $NS scale deploy/order-api --replicas=1
kubectl -n $NS rollout status deploy/order-api --timeout=120s

curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
curl -s -X POST $API/admin/burst  -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'

echo "--- ERROR ---"
kubectl -n $NS logs -l app=order-api --tail=50 | grep ERROR || echo "(没有 ERROR，检查是否读到了正确的 Pod)"

curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}'
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
kubectl -n $NS scale deploy/order-api --replicas=2
```