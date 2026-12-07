#!/usr/bin/env bash
# Собирает образ executor для стенда испытаний в облачной среде.
#
# `uv` внутри сборки не доверяет сертификату прокси среды, поэтому образ собирается
# из временной копии Dockerfile вне репозитория: перед первым `uv sync` в неё добавлены
# файл сертификатов среды и переменные SSL_CERT_FILE, UV_NATIVE_TLS. Dockerfile
# репозитория не меняется.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
IMAGE="${1:-learnflow-executor:trials}"
CA="${SSL_CERT_FILE:-/root/.ccr/ca-bundle.crt}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cp "$CA" "$TMP/ca-bundle.crt"
python3 - "$REPO/services/executor/Dockerfile" "$TMP/Dockerfile" <<'PY'
import sys

source, target = sys.argv[1:3]
lines = open(source, encoding="utf-8").read().splitlines()
out: list[str] = []
patched = False
for line in lines:
    if not patched and line.startswith("RUN --mount=type=cache,target=/root/.cache/uv"):
        out += [
            "COPY --from=ca ca-bundle.crt /usr/local/share/ca-certificates/sec-trials-ca.crt",
            "ENV SSL_CERT_FILE=/usr/local/share/ca-certificates/sec-trials-ca.crt UV_NATIVE_TLS=true",
        ]
        patched = True
    out.append(line)
if not patched:
    sys.exit("Dockerfile executor: не найден первый шаг uv sync")
open(target, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY

docker build --build-context "ca=$TMP" -f "$TMP/Dockerfile" -t "$IMAGE" "$REPO"
