FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py alembic.ini ./
COPY engine/ engine/
COPY migrations/ migrations/
COPY tests/ tests/
RUN mkdir -p runtime && chown 10001:10001 runtime
USER 10001:10001
CMD ["python", "main.py", "watch"]
