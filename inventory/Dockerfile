# The read-only homelab inventory (inventory/server.py). Stdlib only, so nothing is installed.
# Built on the daemon by `make app-images` from this repo's main (scripts/portainer-images.sh):
# merge a change here, then bump the tag in docker-compose.portainer.yml and portainer-images.sh
# together (a tag already on the daemon is not rebuilt).
FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY inventory.py server.py ./
USER 10001:10001
EXPOSE 8000
CMD ["python", "server.py"]
