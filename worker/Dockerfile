# Debian 工作器镜像：同一 Dockerfile 用 BASE_IMAGE 参数分别构建
#   Debian 11: --build-arg BASE_IMAGE=debian:11  (GCC 10 / glibc 2.31 / Python 3.9)
#   Debian 12: --build-arg BASE_IMAGE=debian:12  (GCC 12 / glibc 2.36 / Python 3.11)
# 工作器只需要 gcc（编译候选 C 源码）、libc6-dev（头文件/crt）与 python3（运行代理）。
ARG BASE_IMAGE=debian:12
FROM ${BASE_IMAGE}

ARG BASE_IMAGE
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    WEB_BASE_URL=http://web:8000 \
    PROFILE=debian12 \
    CC=gcc \
    WORK_ROOT=/tmp/gsb-runs \
    MIN_FREE_BYTES=67108864 \
    GSB_DISK_FAULTS=0

# 试跑工作目录：与镜像根分区隔离，容量/余量可独立观测与演示回收
RUN mkdir -p /tmp/gsb-runs

# bullseye 在 2026 年已进入归档：若默认源更新失败，自动切换到 archive.debian.org
# 并关闭 Release 有效期校验，保证两种基础镜像在交付环境都能装齐 GCC。
RUN set -eux; \
    if apt-get update; then \
        echo "apt default sources OK (${BASE_IMAGE})"; \
    else \
        echo "default apt sources failed, switching to archive.debian.org"; \
        for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list.d/*.sources; do \
            [ -f "$f" ] && sed -i \
                -e 's|http://deb.debian.org|http://archive.debian.org|g' \
                -e 's|http://security.debian.org|http://archive.debian.org|g' \
                "$f" || true; \
        done; \
        printf 'Acquire::Check-Valid-Until "false";\nAcquire::AllowInsecureRepositories "true";\n' \
            > /etc/apt/apt.conf.d/99-gsb-archive; \
        apt-get update; \
    fi; \
    apt-get install -y --no-install-recommends \
        gcc \
        libc6-dev \
        python3 \
        ca-certificates \
        bash; \
    rm -rf /var/lib/apt/lists/*; \
    gcc --version | head -1; \
    python3 --version

WORKDIR /app
COPY agent.py runner.py /app/

# 代理以 PID 1 运行；容器日志可直接观察认领/编译/回传过程
CMD ["python3", "/app/agent.py"]
