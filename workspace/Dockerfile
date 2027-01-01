FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 WS_HOST=0.0.0.0 WS_PORT=8010 WS_DATA_DIR=/data
WORKDIR /app
RUN groupadd --gid 10001 workspace && useradd --uid 10001 --gid 10001 --no-create-home workspace \
    && mkdir /data && chown 10001:10001 /data
COPY --chown=10001:10001 workspace.py /app/workspace.py
USER 10001:10001
EXPOSE 8010
CMD ["python3", "/app/workspace.py"]
