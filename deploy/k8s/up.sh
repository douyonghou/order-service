#!/usr/bin/env bash
# 在 WSL 内拉起 kind 集群并把 order-service 部署进去。
# 幂等：集群/镜像已存在就跳过；重跑只会滚动更新。
set -euo pipefail

CLUSTER=${CLUSTER:-order-lab}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
cd "$ROOT"

# ~/.kube 目录属主是 root（历史 kubeadm 留下），kind 写不进去；
# 单独给这个集群一份 kubeconfig，不碰原有 config。
export KUBECONFIG=${KUBECONFIG:-$HOME/.kube-order-lab/config}
mkdir -p "$(dirname "$KUBECONFIG")"

BASE_IMAGE=${BASE_IMAGE:-docker.m.daocloud.io/library/python:3.11-slim}
PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}
TAG=${TAG:-0.3.0}
SKIP_BUILD=${SKIP_BUILD:-0}

echo "== 1/6 kind 集群 =="
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "集群 $CLUSTER 已存在，跳过创建"
else
  kind create cluster --config "$HERE/kind-config.yaml"
fi

if [ "$SKIP_BUILD" != "1" ]; then
  echo "== 2/6 构建镜像（经典构建器：本机 buildx 缺失）=="
  DOCKER_BUILDKIT=0 docker build --target api \
    --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" \
    -t "order-service:${TAG}-api" .
  DOCKER_BUILDKIT=0 docker build --target stub \
    --build-arg BASE_IMAGE="$BASE_IMAGE" --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" \
    -t "order-service:${TAG}-stub" .
else
  echo "== 2/6 跳过构建（SKIP_BUILD=1）=="
fi

echo "== 3/6 把镜像塞进集群节点（免 registry）=="
# kind load 对多平台 manifest 会因缺 digest 失败，退回 ctr import（只导本机这一份）
load_image() {
  local img=$1
  if kind load docker-image --name "$CLUSTER" "$img" >/dev/null 2>&1; then
    echo "loaded: $img"
  else
    echo "kind load 失败，改用 ctr import: $img"
    # 注意不能直连 docker save 的 tar：里面带多平台 index.json，
    # 指向的清单 blob 本机没有，ctr 会报 content digest not found。
    # 只保留 manifest.json + blobs 再导入。
    local stage=/tmp/kind-import-$$
    rm -rf "$stage" && mkdir -p "$stage"
    docker save "$img" -o "$stage/img.tar"
    tar -xf "$stage/img.tar" -C "$stage" manifest.json blobs
    ( cd "$stage" && tar -cf img-plain.tar manifest.json blobs )
    docker exec -i "${CLUSTER}-control-plane" \
      ctr --namespace=k8s.io images import - < "$stage/img-plain.tar" 2>&1 | tail -1
    rm -rf "$stage"
    echo "imported: $img"
  fi
}
load_image "order-service:${TAG}-api"
load_image "order-service:${TAG}-stub"
load_image "postgres:16-alpine"

echo "== 4/6 apply 清单 =="
sed -e "s#order-service:0\.[0-9]*\.0-api#order-service:${TAG}-api#" \
    -e "s#order-service:0\.[0-9]*\.0-stub#order-service:${TAG}-stub#" \
    "$HERE/order-lab.yaml" | kubectl apply -f -

echo "== 5/6 等待就绪 =="
kubectl -n order-lab rollout status deploy/postgres --timeout=180s
kubectl -n order-lab rollout status deploy/payment-stub --timeout=180s
kubectl -n order-lab rollout status deploy/order-api --timeout=180s

echo "== 6/6 探活 =="
kubectl -n order-lab get pods -o wide
for i in $(seq 1 30); do
  if curl -sf localhost:18080/readyz; then echo; break; fi
  sleep 2
done

cat <<EOF

部署完成。宿主端口：order-api http://localhost:18080   payment-stub http://localhost:18081

接入 incident-api 巡检的两种配置（任选）：

1) 按 k8s 部署类型采集 Pod 日志：
   {"name":"order-svc","deploy_type":"k8s",
    "config":{"namespace":"order-lab","workload":"order-api"},
    "git_config":{"provider":"github","repo":"douyonghou/order-service","ref":"main"}}

2) 按本地日志文件采集（把 Pod 日志落到宿主）：
   kubectl -n order-lab logs -f deploy/order-api > logs/order-api.log
   {"name":"order-svc","deploy_type":"local",
    "config":{"paths":["$ROOT/logs/*.log"]},
    "git_config":{"provider":"github","repo":"douyonghou/order-service","ref":"main"}}

演练一次真实池耗尽（Postgres 真实连接池，2+2）：
   curl -s -X POST localhost:18081/admin/faults -H 'Content-Type: application/json' -d '{"delay_ms":2000}'
   curl -s -X POST localhost:18080/admin/faults -H 'Content-Type: application/json' -d '{"hold_conn_during_payment":true}'
   curl -s -X POST localhost:18080/admin/burst  -H 'Content-Type: application/json' -d '{"count":12,"concurrency":12}'
   kubectl -n order-lab logs deploy/order-api | grep ERROR | tail
EOF
