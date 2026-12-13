#!/usr/bin/env bash
# 在 k8s 形态下演练一次真实连接池耗尽，并打印证据。
# 注意：故障开关是进程内存态，多副本时只会命中某一个 Pod，
# 所以演练前先缩到 1 副本，演练完恢复。
set -uo pipefail
export KUBECONFIG=${KUBECONFIG:-$HOME/.kube-order-lab/config}
NS=order-lab
API=localhost:18080
PAY=localhost:18081

REPLICAS=${1:-2}

echo "== 缩到 1 副本，让故障开关只作用于一个进程 =="
kubectl -n $NS scale deploy/order-api --replicas=1 >/dev/null
kubectl -n $NS rollout status deploy/order-api --timeout=120s | tail -1
sleep 2

echo "== readyz（应为 backend=postgres pool_mode=real）=="
curl -s $API/readyz; echo

echo "== 基线：正常下单 =="
curl -s -o /tmp/k.json -w 'http=%{http_code}\n' -X POST $API/api/orders \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"u-9","sku":"SKU-1","qty":1,"amount_cents":990,"idempotency_key":"k8s-base"}'
head -c 200 /tmp/k.json; echo

echo "== 注入：支付 2s 延迟 + 反模式（支付在事务内，占住连接）=="
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}' >/dev/null
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}' >/dev/null

echo "== 12 并发打真实连接池（2+2，等 3s）=="
curl -s -X POST $API/admin/burst -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'; echo

echo "== Pod 日志里的 ERROR（应为 mode=real）=="
kubectl -n $NS logs deploy/order-api --tail=200 | grep ERROR | tail -5
echo "ERROR 条数: $(kubectl -n $NS logs deploy/order-api --tail=200 | grep -c ERROR)"

echo "== 指标 =="
curl -s $API/metrics | grep -E 'db_pool_timeouts_total|db_pool_inflight|orders_total'

echo "== 复位 =="
curl -s -X POST $API/admin/faults -H 'Content-Type: application/json' -d '{"reset":true}' >/dev/null
curl -s -X POST $PAY/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":0}' >/dev/null

echo "== 恢复 $REPLICAS 副本 =="
kubectl -n $NS scale deploy/order-api --replicas=$REPLICAS >/dev/null
kubectl -n $NS get pods -o wide
