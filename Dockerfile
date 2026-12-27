FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS scan
ENV OPENBLAS_NUM_THREADS=1 OMP_THREAD_LIMIT=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1
RUN apk upgrade --no-cache && apk add --no-cache python3 py3-opencv py3-numpy tesseract-ocr tesseract-ocr-data-eng && ln -s /usr/bin/python3 /usr/local/bin/python
WORKDIR /srv
COPY app/__init__.py app/scanner.py app/worker.py app/scan_client.py ./app/
USER 1000:1000
CMD ["python","-m","app.worker"]

FROM python:3.12-alpine3.25@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS excel-deps
COPY preview.txt .
RUN python -m pip install --no-cache-dir --no-compile --only-binary=:all: --require-hashes --target /deps -r preview.txt

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS preview
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1
RUN apk upgrade --no-cache && apk add --no-cache python3 ffmpeg libheif-tools poppler-utils \
    font-dejavu font-liberation font-carlito libreoffice-writer py3-olefile py3-openpyxl py3-defusedxml \
    && ln -s /usr/bin/python3 /usr/local/bin/python
WORKDIR /srv
COPY --from=excel-deps /deps/ ./
COPY app/__init__.py app/office.py app/preview_worker.py app/word_preview.py app/sheet_preview.py ./app/
USER 1000:1000
CMD ["python","-m","app.preview_worker"]

FROM python:3.12-alpine3.25@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS web
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apk upgrade --no-cache
WORKDIR /srv
COPY requirements.txt .
RUN pip install --require-hashes --only-binary=:all: -r requirements.txt
RUN python -m pip uninstall -y pip && rm -rf /usr/local/lib/python3.12/ensurepip
ENV PYTHONPATH=/opt/oidc
COPY app/__init__.py app/main.py app/auth.py app/accounts.py app/library.py app/locations.py app/storage.py app/scan_client.py app/inline.py app/viewer.py app/office.py ./app/
COPY app/web/ ./app/web/
USER 1000:1000
EXPOSE 8443
CMD ["python","-m","uvicorn","app.main:create_app","--factory","--host","0.0.0.0","--port","8443","--ssl-keyfile","/tls/key.pem","--ssl-certfile","/tls/cert.pem","--no-access-log","--no-proxy-headers","--no-server-header","--limit-concurrency","64","--timeout-keep-alive","5"]
