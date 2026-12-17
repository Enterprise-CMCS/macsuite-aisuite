FROM python:3.14-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apk upgrade --no-cache \
    && addgroup -S app \
    && adduser -S -G app -h /app app

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app . .

USER app

EXPOSE 8001

CMD ["uvicorn", "search.routes.endpoint:app", "--host", "0.0.0.0", "--port", "8001"]
