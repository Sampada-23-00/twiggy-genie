FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY twiggy ./twiggy
COPY web ./web
COPY data ./data
COPY evals ./evals
EXPOSE 8000
# Render/Railway/Fly set $PORT; a single worker keeps Genie's in-memory chat state consistent.
CMD ["sh", "-c", "uvicorn twiggy.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
