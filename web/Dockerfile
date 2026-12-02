# 网页服务镜像：FastAPI + Uvicorn。
# 构建上下文为仓库根目录（见 docker-compose.yml 中 context: .）：
#   docker build -f web/Dockerfile -t gsb-inspect-web .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CANDIDATES_DIR=/app/candidates \
    STATIC_DIR=/app/app/static

WORKDIR /app

# 先装依赖（利用层缓存）
COPY web/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt

# 应用代码与内置 C 候选源码/样例
COPY web/app /app/app
COPY candidates /app/candidates

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=10s --retries=20 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=5).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
