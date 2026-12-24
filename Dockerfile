# REVIVAL PVP (REVOKED PVP, TCP 7717). Python stdlib only.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 REVOKED_TELEGRAM_ENABLED=0
WORKDIR /app
COPY network_manager.py mode_profile.py cpu_layout.py railway_entrypoint.sh /app/
COPY 00_SHARED_STATIC /app/00_SHARED_STATIC
# Pristine copy: /app/05_PVP_7717 is the volume, the entrypoint refreshes code on it.
COPY 05_PVP_7717 /image/05_PVP_7717
EXPOSE 7717
CMD ["bash", "/app/railway_entrypoint.sh"]
