# Build from the repo root: docker build --platform linux/amd64 -f appstore/Dockerfile .
FROM python:3.12-slim AS tools
WORKDIR /t
# Exact releases, checked against known hashes. To update: change the version and the hash together.
ADD --checksum=sha256:93ba17493f20b9dbd49c1a421801714bda6200af2b0ff38a4d3f22c322431f40 \
    https://github.com/majd/ipatool/releases/download/v2.8.3/ipatool-2.8.3-linux-amd64.tar.gz ipatool.tgz
ADD --checksum=sha256:9f842e6553f38a218968e09776a17cf00d30ff07e7feaef8186e143fa121f024 \
    https://github.com/DrWhax/unfairplay/releases/download/v0.4.0/unfairplay-v0.4.0-linux-amd64.tar.gz unfairplay.tgz
ADD https://raw.githubusercontent.com/majd/ipatool/v2.8.3/LICENSE /out/licenses/ipatool-LICENSE
RUN tar xzf ipatool.tgz && tar xzf unfairplay.tgz \
 && install -m 755 bin/ipatool-2.8.3-linux-amd64 /out/ipatool \
 && install -m 755 unfairplay-v0.4.0-linux-amd64/unfairplay /out/unfairplay \
 && for f in LICENSE NOTICE LICENSE-DARKPHOENIX.txt LICENSE-MACOSFAIRFREE.txt; do \
      install -m 644 "unfairplay-v0.4.0-linux-amd64/$f" "/out/licenses/unfairplay-$f"; done \
 && chmod 644 /out/licenses/*

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data RUN_DIR=/run/appstore \
    XDG_CACHE_HOME=/data/cache TMPDIR=/tmp
WORKDIR /srv
COPY appstore/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=tools /out /opt/tools
COPY appstore/*.py ./appstore/
RUN printf '#!/bin/sh\ncd /srv && exec python -m appstore.cli "$@"\n' > /usr/local/bin/appstore \
 && chmod 755 /usr/local/bin/appstore && chmod -R a+rX /srv && mkdir /data && chown 99:100 /data
USER 99:100
EXPOSE 8687
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8687/healthz', timeout=4)"]
CMD ["python", "-m", "appstore.server"]
