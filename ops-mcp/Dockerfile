FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS node
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS build
COPY requirements.txt /build/
RUN pip install --no-cache-dir --prefix=/opt/python -r /build/requirements.txt
ADD --checksum=sha256:8791ec7c8966b61420d55103a5fb948de9f0ca3d7306d789734975ad9704bdb0 https://dl.k8s.io/release/v1.31.14/bin/linux/amd64/kubectl /opt/bin/kubectl
ADD --checksum=sha256:775f1384d55decfad228e7196a3f683791914f92a473f78fc47700531c29dfef https://github.com/getsops/sops/releases/download/v3.11.0/sops-v3.11.0.linux.amd64 /opt/bin/sops

FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/python /usr/local
COPY --from=build --chmod=0755 /opt/bin/ /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/
WORKDIR /app
COPY server.py clients.py policy.py changes.py gitops.py operations.py ./
USER 65532:65532
RUN git --version && node -v && sops --version --disable-version-check && kubectl version --client && python -c "from server import build; build(None)"
EXPOSE 8085
ENTRYPOINT ["python", "server.py"]
