# Reddit Farm Console — Docker 镜像
# 基于 Python 3.11，轻量部署
FROM python:3.11-slim

WORKDIR /app

# 系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制源码
COPY server.py .
COPY safe_farmer.py .
COPY farm_worker.py .
COPY account_store.py .
COPY static/ ./static/

# 健康检查
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:8081/')" || exit 1

# 运行
EXPOSE 8081
CMD ["python3", "server.py"]
