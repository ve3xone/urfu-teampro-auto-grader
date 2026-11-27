# digest multi-arch индекса python:3.10-slim на 2026-11-28, обновлять вместе с lock-файлом
FROM python@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d

LABEL maintainer="ve3xone"

WORKDIR /app

# requirements.txt: lock-файл с хешами, собирается из requirements.in:
# uv pip compile requirements.in --python-version 3.10 --python-platform x86_64-unknown-linux-gnu --generate-hashes -o requirements.txt
COPY requirements.txt ./

RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt

# credentials.json в образ не кладём, он монтируется томом (см. docker-compose.yml)
COPY main.py ./

USER nobody

CMD ["python", "main.py"]
