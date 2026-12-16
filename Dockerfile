FROM python:3.13-slim
WORKDIR /app
RUN pip install --disable-pip-version-check --no-cache-dir pillow==13.0.0 \
    && mkdir /state && chown 10001:10001 /state
COPY server.py .
COPY samples/ samples/
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1 WOOKEYS_STATE=/state
CMD ["python", "server.py"]
