# order-lab 故障演练手册

本手册所有命令只作用于 **`order-lab` 命名空间**，用于给 agentmesh-incident-api 制造可被巡检检出的真实异常。
每条演练都遵循同一节奏：**注入 → 触发业务 → 确认日志出现 ERROR → 复位**。

## 环境

| 项 | 值 |
|---|---|
| 集群 | 本机 kubeadm（`kubernetes-admin@kubernetes`，v1.28.15，containerd 2.2.1） |
| 命名空间 | `order-lab` |
| order-api | NodePort `172.27.222.44:30180`，Pod 标签 `app=order-api` |
| payment-stub | NodePort `172.27.222.44:30181`，Pod 标签 `app=payment-stub` |
| Postgres | ClusterIP `postgres:5432`，`DB_POOL_SIZE=2` `DB_MAX_OVERFLOW=2` `DB_POOL_TIMEOUT=3` |
| 采集方式 | `kubectl logs -n order-lab -l app=order-api` |

```bash
API=http://172.27.222.44:30180
PAY=http://172.27.222.44:30181
NS=order-lab
```

## 前置：先缩到 1 副本

故障开关是**进程内存态**，2 副本时只有被调到的那个 Pod 生效；平台采集又只读**第一个**匹配 Pod。
不缩副本会出现"日志里有 ERROR，但巡检读不到"的假阴性。

```bash
kubectl -n $NS scale deploy/order-api --replicas=1
kubectl -n $NS rollout status deploy/order-api --timeout=120s

# 确认端点就绪（应回 backend=postgres pool_mode=real）
curl -s $API/readyz
```

演练结束恢复：

```bash
kubectl -n $NS scale deploy/order-api --replicas=2
```

---

## ① 支付下游变慢 → 上游超时（504）

**注入**

```bash
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":5000}'
```

**触发**

```bash
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990}'
```

**期望**：约 3s 后返回 `504`，库存被回补。

```bash
kubectl -n $NS logs -l app=order-api --tail=20 | grep ERROR
```

```
ERROR [order-svc.payment]  event=payment_timeout order_id=... timeout=3.0s err=ReadTimeout
ERROR [order-svc.api]      method=POST path=/api/orders status=504 upstream_failure
```

**复位**

```bash
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```

---

## ② 真实连接池耗尽（429 + QueuePool 打满）

这是最贴近"真事故"的一条：支付网络等待发生在事务内（反模式），连接被占死，Postgres 真实池打满。

**注入**

```bash
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
```

**触发**

```bash
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
```

**期望**：约 8–10s 完成，结果形如 `{"success":5,"db_pool_timeout":7}`。

```bash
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

```bash
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}'
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}'
```

---

## ③ 慢事务（连接被自己 sleep 占住）

**注入并触发**

```bash
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"db_slow_ms":2500}'
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
```

**期望**：单请求耗时 ≥2.5s，并发超过池上限后同样出现 `db_pool_timeout`。

```bash
kubectl -n $NS logs -l app=order-api --tail=30 | grep -E 'db_slow_injected|db_pool_timeout'
curl -s $API/metrics | grep order_place_ms_sum
```

**复位**：`{"reset":true}`

---

## ④ 行锁争用（持有行锁到提交前）

**注入并触发**

```bash
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"lock_hold_ms":3000}'
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":6,"concurrency":6}'
```

**期望**：同一 SKU 的并发扣减在锁上排队，整体耗时显著拉长；日志出现 `event=lock_hold_injected`。
Postgres 侧可另开一窗观察等待：

```bash
kubectl -n $NS exec deploy/postgres -- psql -U order -d orders \
  -c "select pid, wait_event_type, wait_event, state, query from pg_stat_activity where datname='orders';"
```

**复位**：`{"reset":true}`

---

## ⑤ 让订单直接失败（验证补偿链路）

**注入**

```bash
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"fail_fast":true}'
```

**触发前先记库存，触发后再比一次**

```bash
curl -s $API/api/inventory/SKU-2
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-2","qty":1,"amount_cents":100}'
curl -s $API/api/inventory/SKU-2
```

**期望**：返回 `502`，两次库存**相同**（补偿回补成功）。

```bash
kubectl -n $NS logs -l app=order-api --tail=20 | grep -E 'forced_failure|status=502'
```

**复位**：`{"reset":true}`

---

## ⑥ 幂等重放（不该重复扣库存）

```bash
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990,"idempotency_key":"k-001"}'
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-1","qty":1,"amount_cents":990,"idempotency_key":"k-001"}'
```

**期望**：第一次 `201`，第二次 `200` 且 `duplicate=true`，`order_id` 相同，库存只扣一次。

---

## ⑦ 库存不足（业务异常，非故障注入）

```bash
curl -s -X POST $API/api/orders -H 'Content-Type: application/json' \
  -d '{"user_id":"u-1","sku":"SKU-2","qty":99999,"amount_cents":100}'
```

**期望**：`409`，响应含 `insufficient_stock available=<当前库存>`。

---

## ⑧ Pod 起不来（重启 / CrashLoop 类异常）

**注入**

```bash
kubectl -n $NS set env deploy/order-api \
  DB_URL=postgresql+asyncpg://order:wrongpass@postgres:5432/orders
kubectl -n $NS get pods -l app=order-api -w
```

**期望**：Pod `CrashLoopBackOff`，`RESTARTS` 持续上涨，日志里有 `ERROR ... Application startup failed`。

**复位**

```bash
kubectl -n $NS set env deploy/order-api \
  DB_URL=postgresql+asyncpg://order:order@postgres:5432/orders
kubectl -n $NS rollout status deploy/order-api --timeout=180s
```

---

## 巡检检出须知

1. **只看日志尾部 200 行**。灌太多正常日志会把 ERROR 顶出窗口，演练后尽快巡检。
2. **只读第一个匹配 Pod**。多副本时务必先缩到 1，或把 `label_selector` 精确到某个 Pod 名。
3. **故障开关不会自动过期**。不复位就一直生效，会造成后续巡检持续报警。
4. ERROR 关键字命中规则：`ERROR / FATAL / panic / OOMKilled / Exception`。
5. 巡检入口：UI 的"巡检"按钮，或 `POST /api/inspect {"service_id":"<svc-id>"}`。

## 一键模板

```bash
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
