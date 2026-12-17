FROM python:3.11-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY datapilot ./datapilot
COPY scripts ./scripts
COPY web ./web
COPY data/knowledge ./data/knowledge
COPY data/evaluation ./data/evaluation

EXPOSE 8090
CMD ["uvicorn", "datapilot.main:app", "--host", "0.0.0.0", "--port", "8090"]
