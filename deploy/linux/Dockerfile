FROM python:3.14-slim-bookworm@sha256:3fe1a0b6c2d6b2ebb572906cdabeca75aeb558c0c17db5ffefbcf8094871c32b AS wheels
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-production.txt ./
COPY deploy/linux/requirements-linux.txt ./
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements-linux.txt

FROM python:3.14-slim-bookworm@sha256:3fe1a0b6c2d6b2ebb572906cdabeca75aeb558c0c17db5ffefbcf8094871c32b
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHON_DOTENV_DISABLED=1 \
    DJANGO_SETTINGS_MODULE=litmate_project.container_settings
RUN apt-get update && apt-get install -y --no-install-recommends libmariadb3 tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 litmate && useradd -u 10001 -g litmate -M litmate
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    pip install --no-index --no-cache-dir /wheels/*.whl
WORKDIR /app
RUN install -d -o litmate -g litmate /app/logs
COPY . .
USER litmate
CMD ["gunicorn", "-c", "deploy/linux/gunicorn_conf.py", "deploy.linux.wsgi:application"]
