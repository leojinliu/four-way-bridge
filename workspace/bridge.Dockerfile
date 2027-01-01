# Build from the repository root; keep credentials out of the build context
# with the adjacent Dockerfile-specific ignore file (modern Docker/BuildKit).
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py /app/app.py
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --no-access-log --port ${PORT:-8000}"]
