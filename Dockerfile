FROM python:3.12-slim

LABEL org.opencontainers.image.title="hd-iptv" \
      org.opencontainers.image.description="央视 / 卫视 1080P 直播源自动采集、清洗、测速、分发" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    LANG=C.UTF-8 \
    TZ=Asia/Shanghai \
    HDIPTV_PORT=9797

# slim 镜像里没有 zoneinfo，只设 TZ 不会生效，日志会走 UTC、比北京时间慢 8 小时
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 只拷贝运行所需文件；项目零第三方依赖，无需 pip install
COPY iptvhd ./iptvhd
COPY web ./web
COPY config ./config
COPY examples ./examples

# 配置目录会被宿主机挂载覆盖。iptvhd/defaults 里带了一份同样的模板，
# 挂载成空目录时程序启动会自动把默认配置写回去，不至于跑出 0 个频道。
RUN mkdir -p /app/output /app/config

EXPOSE 9797

# 端口由 HDIPTV_PORT 决定（默认 9797）。host 网络下它就是 NAS 上的端口；
# 健康检查也跟着同一个变量走，改端口只需要改这一处。
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request,sys; p=os.environ.get('HDIPTV_PORT','9797'); sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % p, timeout=3).status==200 else 1)"

CMD ["sh", "-c", "exec python -m iptvhd serve --host 0.0.0.0 --port ${HDIPTV_PORT:-9797}"]
