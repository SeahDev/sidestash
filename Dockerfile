FROM python:3.12-slim
# PUID/PGID: the user the server runs as (Unraid's nobody:users by default).
# FORWARDED_ALLOW_IPS: proxies trusted to report the visitor's address (used for sign-in throttling).
#   Private addresses by default: a proxy or tunnel on your network. Never "*": visitors could then make one up.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data TMPDIR=/data/tmp PORT=8686 \
    PUID=99 PGID=100 \
    FORWARDED_ALLOW_IPS=127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh
EXPOSE 8686
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD ["python", "-c", "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/healthz', timeout=4).close()"]
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
