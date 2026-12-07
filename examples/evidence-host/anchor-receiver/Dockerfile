# Anchor receiver for the evidence host. STARTING TEMPLATE; see ../README.md -> Audit chain anchors.
#
# One file of stdlib Python plus `cryptography` for Ed25519. The pin matches the platform's requirements.lock, so the
# signature check here is the same library the application signs with.
FROM python:3.14-slim

RUN pip install --no-cache-dir cryptography==50.0.2 \
    && useradd --system --uid 10002 --home-dir /data --shell /usr/sbin/nologin anchor \
    && mkdir -p /data && chown anchor /data

COPY receiver.py /app/receiver.py

USER anchor
EXPOSE 8080
CMD ["python", "-u", "/app/receiver.py"]
