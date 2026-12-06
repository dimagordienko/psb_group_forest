FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM base AS pdf
RUN pip install --no-cache-dir --target=/opt/pdf "PyMuPDF==1.28.2"

FROM base AS engine
COPY main.py start.py alembic.ini ./
COPY preload/ preload/
COPY engine/ engine/
COPY migrations/ migrations/
COPY tests/ tests/
RUN mkdir -p runtime && chown 10001:10001 runtime
USER 10001:10001
CMD ["python", "main.py", "watch"]

FROM engine AS contacts
COPY --from=pdf /opt/pdf /opt/pdf
ENV PYTHONPATH=/opt/pdf
CMD ["python", "-m", "engine.contact_worker", "--watch"]

FROM engine AS application
