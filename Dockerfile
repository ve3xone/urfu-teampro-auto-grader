FROM python:3.10-slim

WORKDIR /app

# requirements.txt — lock с хешами, генерится из requirements.in:
# uv pip compile requirements.in --python-version 3.10 --python-platform x86_64-unknown-linux-gnu --generate-hashes -o requirements.txt
COPY requirements.txt ./

RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt

# credentials.json не запекаем в образ — монтируется томом (см. docker-compose.yml)
COPY main.py ./

USER nobody

CMD ["python", "main.py"]
