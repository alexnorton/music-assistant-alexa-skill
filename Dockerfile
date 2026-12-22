FROM python:3.13-slim-trixie
WORKDIR /app
COPY pyproject.toml uv.lock ./
ARG QUEUE=false
RUN --mount=from=ghcr.io/astral-sh/uv:0.12.9,source=/uv,target=/bin/uv \
    if [ "$QUEUE" = true ]; then set -- --extra queue; fi && uv sync --locked --no-dev --no-cache "$@"
# Compile the ASK SDK once before switching to the read-only runtime user.
RUN .venv/bin/python -W "ignore:invalid escape sequence:SyntaxWarning" -m compileall -q \
    .venv/lib/python*/site-packages/ask_sdk_core .venv/lib/python*/site-packages/ask_sdk_model
COPY app.py ./
USER 65534:65534
CMD [".venv/bin/uvicorn", "app:app", "--host", "0.0.0.0", "--no-access-log"]
