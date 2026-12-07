FROM python:3.12-slim

# 离线换机助手：纯 Flask 应用，运行期不访问任何外部服务。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码
COPY app ./app
COPY run.py ./run.py

EXPOSE 8000

# 容器内健康检查：直接打 /api/health
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# 单 worker + 多线程：会话状态保存在进程内存中，多 worker 会导致会话割裂。
# 该工具为单值班员工作台，单 worker 足够。
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "8", \
     "-b", "0.0.0.0:8000", "--access-logfile", "-", "--error-logfile", "-", \
     "app.server:app"]
