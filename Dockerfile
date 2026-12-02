# One connector app per container. Build: docker build -t open-mcp-nextcloud:<tag> .
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.lock build.lock ./
# A fixed date makes two builds of one commit the same, file by file.
RUN SOURCE_DATE_EPOCH=315532800 pip install --require-hashes --no-deps -r requirements.lock
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY src ./src
RUN pip install --require-hashes --no-deps -r build.lock && SOURCE_DATE_EPOCH=315532800 pip install --no-deps --no-build-isolation . && pip uninstall -y setuptools && useradd --system --uid 10001 --home /data connector && mkdir -p /data && chown connector /data
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
ENTRYPOINT ["open-connectors", "serve", "--host", "0.0.0.0", "--port", "8000"]
CMD ["--config", "/config/connector.toml"]
