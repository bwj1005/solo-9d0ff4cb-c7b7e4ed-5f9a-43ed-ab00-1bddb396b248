FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 仅安装运行依赖（Flask + gunicorn）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用、样包生成器与样包
COPY app ./app
COPY samples ./samples
COPY scripts ./scripts
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && python samples/make_samples.py \
    && mkdir -p /app/data/demo_target /app/data/uploads /app/data/reports

EXPOSE 8000

# 演示镜像以 root 运行，保证 bind mount 的 ./data 在任意宿主机上可写；
# 该服务仅用于本地演示，不暴露公网。
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["gunicorn", "-w", "2", "-b", "0.0.0.0:8000", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", "app.wsgi:application"]
