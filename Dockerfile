ARG PYTHON_IMAGE=python:3.14-slim-bookworm
FROM ${PYTHON_IMAGE} AS builder

RUN apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir uv==0.12.20
WORKDIR /app

COPY pyproject.toml uv.lock* ./

RUN uv sync --locked --no-dev --no-install-project

FROM ${PYTHON_IMAGE}

ENV PYTHONUNBUFFERED=1
ENV PATH="/app/.venv/bin:$PATH"

# 安装 ffmpeg 和相关解码器
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libavcodec-extra && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY pyproject.toml ./
COPY main.py onvif_runtime.py camera_probe.py access_policy.py ./
COPY audio_analysis.py video_analysis.py media_runtime.py media_check.py probe_metrics.py ./
COPY scripts/check_wsdl.py ./scripts/

RUN python main.py --check-wsdl

EXPOSE 9121

CMD ["python", "main.py"]
