# digest multi-arch индекса python:3.14-slim на 2026-12-31, обновлять вместе с lock-файлом
FROM python@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

LABEL maintainer="ve3xone"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app

# requirements.txt: lock-файл с хешами, собирается из requirements.in:
# uv pip compile requirements.in --python-version 3.14 --python-platform x86_64-unknown-linux-gnu --generate-hashes -o requirements.txt
COPY requirements.txt ./

RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt

# credentials.json в образ не кладём: он монтируется томом или заменяется
# переменными URFU_USERNAME и URFU_PASSWORD (см. README)
COPY main.py ./

USER nobody

CMD ["python", "main.py"]
