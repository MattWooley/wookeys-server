FROM python:3.13-slim
WORKDIR /app
# ffmpeg reads GIFs and makes previews; gifsicle makes smaller GIFs; anthropic is only used with your own API key.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg gifsicle \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --disable-pip-version-check --no-cache-dir anthropic==2.23.0 \
    && mkdir /state /data && chown 10001:10001 /state /data
COPY server.py .
COPY gifserver/ gifserver/
COPY samples/ samples/
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1 WOOKEYS_STATE=/state WOOKEYS_GIF_DATA=/data
CMD ["python", "server.py"]
