# syntax=docker/dockerfile:1

# 构建与运行共用固定的多架构索引，保持 Python 和 musl ABI 一致。
FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd AS base

FROM base AS builder
ARG TARGETARCH
COPY requirements.txt .

# 常用平台直接下载 wheel。缺少兼容包时才安装编译工具，并独立生成完整的 wheel 集合。
RUN --mount=type=cache,id=rule-bot-pip-${TARGETARCH},target=/root/.cache/pip \
    set -eu; \
    if pip download --only-binary=:all: --dest /binary -r requirements.txt; then \
        mv /binary /wheels; \
    else \
        apk add --no-cache --virtual .build-deps \
            gcc g++ make libffi-dev libsodium-dev musl-dev python3-dev rust cargo openssl-dev pkgconfig; \
        export CARGO_NET_GIT_FETCH_WITH_CLI=true CARGO_BUILD_JOBS=4; \
        export OPENSSL_DIR=/usr OPENSSL_LIBDIR=/usr/lib; \
        export PKG_CONFIG_PATH=/usr/lib/pkgconfig PKG_CONFIG_LIBDIR=/usr/lib/pkgconfig; \
        pip install --upgrade pip setuptools wheel; \
        pip wheel --wheel-dir /wheels -r requirements.txt; \
        apk del .build-deps; \
    fi

# 运行阶段：使用与构建阶段相同的最小化镜像
FROM base

# 设置运行时环境变量
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PIP_NO_CACHE_DIR=1
ENV TZ=Asia/Shanghai

# 固定的 Python Alpine 基础镜像已包含 CA 证书与时区数据，仅配置运行时区。
RUN cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone

WORKDIR /app

# 使用非 root 用户运行（安全考虑）
RUN addgroup -g 1000 appuser && \
    adduser -D -s /bin/sh -u 1000 -G appuser appuser && \
    mkdir -p /app/data && \
    chown appuser:appuser /app/data

# 只读挂载构建阶段的 wheel，不把临时 wheelhouse 写入运行镜像层。
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-index --no-compile /wheels/*.whl

# 复制应用代码
COPY --chown=appuser:appuser src/ ./src/

USER appuser

# Documentation only; listeners remain disabled unless explicitly configured.
EXPOSE 8765 7654

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-m", "src.healthcheck"]

CMD ["python", "-m", "src.main"]
