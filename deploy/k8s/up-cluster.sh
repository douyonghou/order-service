#!/usr/bin/env bash
# 部署到你自己的 kubeadm 集群（默认 kubeconfig），不是 kind。
# 镜像走本地 registry localhost:5000（你的 containerd 已经在用这条路，
# incident-web 就是 localhost:5000/agentmesh/incident-web:0.2.3）。
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
cd "$ROOT"

BASE_IMAGE=${BASE_IMAGE:-docker.m.daocloud.io/library/python:3.11-slim}
PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}
TAG=${TAG:-0.3.0}
REG=${REG:-localhost:5000}
NS=order-lab
# 30080 被 incident-web 占了，这里错开
NODEPORT_API=${NODEPORT_API:-30180}
NODEPORT_STUB=${NODEPORT_STUB:-30181}

echo "== 0/5 确认目标集群 =="
kubectl config current-context
kubectl get nodes -o wide | tail -2

if [ "${SKIP_BUILD:-0}" != "1" ]; then
  echo "== 1/5 构建并打 registry tag =="
  DOCKER_BUILDKIT=0 docker build --target api \
    --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" \
    -t "order-service:${TAG}-api" .
  DOCKER_BUILDKIT=0 docker build --target stub \
    --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" \
    -t "order-service:${TAG}-stub" .
  docker tag "order-service:${TAG}-api"  "$REG/order-service:${TAG}-api"
  docker tag "order-service:${TAG}-stub" "$REG/order-service:${TAG}-stub"
else
  echo "== 1/5 跳过构建 =="
fi

echo "== 2/5 推到本地 registry =="
docker push "$REG/order-service:${TAG}-api"  | tail -1
docker push "$REG/order-service:${TAG}-stub" | tail -1
# Postgres 也用 registry 里的，集群节点拉不动 Docker Hub
if ! docker image inspect "$REG/library/postgres:16-alpine" >/dev/null 2>&1; then
  docker tag postgres:16-alpine "$REG/library/postgres:16-alpine" 2>/dev/null || {
    docker pull --platform linux/amd64 docker.m.daocloud.io/library/postgres:16-alpine
    docker tag docker.m.daocloud.io/library/postgres:16-alpine "$REG/library/postgres:16-alpine"
  }
fi
docker push "$REG/library/postgres:16-alpine" | tail -1

echo "== 3/5 apply（镜像换 registry、NodePort 错开 30080）=="
sed -e "s#order-service:0\.[0-9]*\.0-api#${REG}/order-service:${TAG}-api#g" \
    -e "s#order-service:0\.[0-9]*\.0-stub#${REG}/order-service:${TAG}-stub#g" \
    -e "s#image: postgres:16-alpine#image: ${REG}/library/postgres:16-alpine#g" \
    -e "s#nodePort: 30080#nodePort: ${NODEPORT_API}#g" \
    -e "s#nodePort: 30081#nodePort: ${NODEPORT_STUB}#g" \
    "$HERE/order-lab.yaml" | kubectl apply -f -

echo "== 4/5 等待就绪 =="
kubectl -n $NS rollout status deploy/postgres --timeout=180s | tail -1
kubectl -n $NS rollout status deploy/payment-stub --timeout=180s | tail -1
kubectl -n $NS rollout status deploy/order-api --timeout=180s | tail -1
kubectl -n $NS get pods -o wide

echo "== 5/5 探活（节点即本机，NodePort 直接可达）=="
NODEIP=$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')
for i in $(seq 1 30); do
  if curl -sf "http://$NODEIP:$NODEPORT_API/readyz"; then echo; break; fi
  sleep 2
done

cat <<EOF

已部署到你的集群：namespace=$NS
  order-api     http://$NODEIP:$NODEPORT_API
  payment-stub  http://$NODEIP:$NODEPORT_STUB
  指标           http://$NODEIP:$NODEPORT_API/metrics

巡检注册（用默认 kubeconfig 即可，不用再传 kubeconfig 字段）：
{"name":"order-svc","deploy_type":"k8s",
 "config":{"namespace":"$NS","label_selector":"app=order-api"},
 "git_config":{"provider":"github","repo":"douyonghou/order-service","ref":"main"}}

演练真池耗尽：
  curl -s -X POST http://$NODEIP:$NODEPORT_STUB/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
  curl -s -X POST http://$NODEIP:$NODEPORT_API/admin/faults  -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
  curl -s -X POST http://$NODEIP:$NODEPORT_API/admin/burst   -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
  kubectl -n $NS logs deploy/order-api --tail=50 | grep ERROR

清理：kubectl delete ns $NS
EOF
