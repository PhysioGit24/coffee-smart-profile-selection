# The whole app: web UI, shot recording and the `recommend` command.
# Normally started with `docker compose up -d`; see the README.
FROM python:3.12-slim

# git fetches the community profiles; tzdata gives shots the right local time.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY schema ./schema
COPY src ./src
# Editable because the code finds schema/ next to src/.
RUN pip install --no-cache-dir -e ".[power,roast]"

# Not root. The folder is created here so the volume mounted on it is writable.
RUN useradd --create-home app && mkdir data && chown app:app data
USER app
VOLUME /app/data

ENV PYTHONUNBUFFERED=1
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/', timeout=4)"
CMD ["recommend", "serve", "--host", "0.0.0.0"]
