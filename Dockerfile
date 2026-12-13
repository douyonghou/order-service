# 一份代码两种角色：api 与 payment-stub 共用同一镜像层，只换启动命令。
# 基础镜像用 ARG 传，便于在拉不动 Docker Hub 的网络里换成镜像站。
ARG BASE_IMAGE=python:3.11-slim

FROM ${BASE_IMAGE} AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/srv \
    DB_URL=sqlite+aiosqlite:////data/order.db \
    PAY_URL=http://127.0.0.1:18081/pay

# 装依赖单独一层，改代码不会重复装包
WORKDIR /srv
COPY requirements.txt ./
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r requirements.txt -i ${PIP_INDEX_URL}

COPY app ./app
COPY payment_stub ./payment_stub

# 非 root 运行；/data 放 sqlite 库，容器删除即丢，需要留存就挂卷
RUN useradd --system --uid 10001 --create-home app \
    && mkdir -p /data && chown -R app:app /data /srv
USER app

# ---- API ----
FROM base AS api
ENV SERVICE_NAME=order-svc
EXPOSE 18080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:18080/healthz', timeout=2).status==200 else 1)"
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

# ---- 支付桩 ----
# 故意做得很笨：固定成功率、可注入延迟，用来制造真实的下游超时
FROM base AS stub
ENV SERVICE_NAME=payment-stub
EXPOSE 18081
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:18081/healthz', timeout=2).status==200 else 1)"
CMD ["python", "-m", "uvicorn", "payment_stub.app:app", "--host", "0.0.0.0", "--port", "18081"]
