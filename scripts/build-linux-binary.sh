#!/usr/bin/env bash
set -euo pipefail

PROJECT_VERSION="$(python scripts/release_version.py)"
if [[ -n "${VERSION:-}" && "$VERSION" != "$PROJECT_VERSION" ]]; then
  echo "VERSION 与 pyproject.toml 不一致，停止构建" >&2
  exit 1
fi
VERSION="$PROJECT_VERSION"
ARCHIVE_NAME="onvif-exporter-linux-x86_64-v${VERSION}"

if command -v apt-get >/dev/null 2>&1; then
  apt-get update
  apt-get install -y --no-install-recommends build-essential binutils ffmpeg
  rm -rf /var/lib/apt/lists/*
fi

python -m pip install --no-cache-dir uv==0.12.20
uv sync --locked --no-dev --group build
uv pip check

# onvif-zeep installs wsdl/ beside onvif/, outside --collect-all onvif.
WSDL_DIR="$(.venv/bin/python - <<'PY'
from importlib.metadata import distribution

print(distribution("onvif-zeep").locate_file("wsdl"))
PY
)"

rm -rf build dist release onvif-exporter.spec "${ARCHIVE_NAME}.spec"

.venv/bin/pyinstaller \
  --clean \
  --noconfirm \
  --onefile \
  --name onvif-exporter \
  --additional-hooks-dir scripts/pyinstaller-hooks \
  --add-data "pyproject.toml:." \
  --add-data "${WSDL_DIR}:wsdl" \
  --collect-all anyio \
  --collect-all fastapi \
  --collect-all onvif \
  --collect-all starlette \
  --collect-all uvicorn \
  --collect-all zeep \
  --hidden-import _webrtcvad \
  main.py

# Run outside the checkout so only files bundled into the executable are available.
(
  binary="$PWD/dist/onvif-exporter"
  workdir="$(mktemp -d)"
  trap 'rmdir "$workdir"' EXIT
  cd "$workdir"
  [[ "$("$binary" --version)" == "onvif-exporter $VERSION" ]] || {
    echo "二进制内置版本与 pyproject.toml 不一致" >&2
    exit 1
  }
  "$binary" --check-wsdl
  "$binary" --check-media
)

mkdir -p "release/${ARCHIVE_NAME}"
cp dist/onvif-exporter "release/${ARCHIVE_NAME}/onvif-exporter"
cat > "release/${ARCHIVE_NAME}/README.md" <<EOF
# ONVIF Exporter Linux Binary

This archive contains the Linux x86_64 PyInstaller build of ONVIF Exporter v${VERSION}.

Runtime requirement on Debian LXC:

\`\`\`bash
sudo apt-get update
sudo apt-get install -y ffmpeg
chmod +x ./onvif-exporter
./onvif-exporter --check-wsdl
./onvif-exporter --check-media
CV_WORKER_COUNT=1 CV_WORKER_TASK_LIMIT=1 ONVIF_MAX_CONCURRENCY=4 ./onvif-exporter
\`\`\`

The service listens on 0.0.0.0:9121 by default.
EOF

tar -C release -czf "release/${ARCHIVE_NAME}.tar.gz" "${ARCHIVE_NAME}"
ls -lh "release/${ARCHIVE_NAME}.tar.gz"
