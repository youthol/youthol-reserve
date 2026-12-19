# ===== 信息公开·公示期预约站  Dockerfile =====
# 基于 python:3.9-slim；装 flask / lxml / ddddocr（验证码识别，带 onnxruntime）
#
# 国内网络注意：本文件已内置国内源（pip 清华源 / apt debian 源），
#   若 Docker Hub 拉不下来，把第一行换成 1Panel 的镜像加速地址即可：
#   FROM docker.1panel.live/library/python:3.9-slim
FROM python:3.9-slim

# 时区 + 中文 locale（log 时间用）
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8

WORKDIR /app

# 系统库：onnxruntime / opencv-python-headless 在 slim 上需要的运行时
# apt 换国内源（debian bookworm 的 deb.debian.org 在国内可能慢/超时）
RUN sed -i -e 's|http://deb.debian.org|https://mirrors.ustc.edu.cn|g' \
           -e 's|http://security.debian.org|https://mirrors.ustc.edu.cn|g' \
           /etc/apt/sources.list.d/*.list /etc/apt/sources.list 2>/dev/null || true \
    && apt-get update && apt-get install -y --no-install-recommends \
        libglib2.0-0 \
        libgomp1 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 依赖：lxml 有 wheel；ddddocr 需要 onnxruntime + opencv-python-headless
# pip 走国内镜像源（可被 build-arg 覆盖）
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码（只拷运行必需的）
COPY app.py webplus_client.py create_placeholder_impl.py /app/
COPY scripts/ /app/scripts/
COPY templates/ /app/templates/

# 数据目录（SQLite + 备份）；挂载卷后会覆盖
RUN mkdir -p /app/backups /data

# 正式运行默认监听 0.0.0.0（容器内要能被映射出去）
ENV HOST=0.0.0.0 \
    PORT=5000

EXPOSE 5000

# 健康检查（用 python 自带 urllib，避免额外装 curl）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/login', timeout=4).status==200 else 1)"

CMD ["python", "-u", "app.py"]
