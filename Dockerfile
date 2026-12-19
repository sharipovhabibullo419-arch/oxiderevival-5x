# OxideRevival 5X — игровой сервер (Python 3.12, без внешних зависимостей)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    REVOKED_PAID_ACCESS=0 \
    REVOKED_TELEGRAM_ENABLED=0 \
    DATA_DIR=/data \
    PORT=7778 \
    HEALTH_PORT=8080

WORKDIR /app
COPY . /app

# pristine copy of the mode folder: entrypoint uses it to refresh code on the volume
RUN cp -a /app/01_SURVIVAL_1X_7778 /app/.image_mode \
 && chmod +x /app/railway_entrypoint.sh \
 && python3 -m py_compile /app/network_manager.py /app/health.py /app/.image_mode/server.py

# 7778 — игровой TCP (его укажем в Railway → Settings → Networking → TCP Proxy)
# 8080 — необязательная HTTP-страница статуса
EXPOSE 7778 8080

CMD ["bash", "/app/railway_entrypoint.sh"]
