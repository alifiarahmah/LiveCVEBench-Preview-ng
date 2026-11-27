FROM ghcr.io/astral-sh/uv:0.7.13-bookworm-slim AS build

ENV UV_PYTHON_INSTALL_DIR=/opt/livecvebench-test-tools/python
RUN mkdir -p /opt/livecvebench-test-tools/bin \
    && cp /usr/local/bin/uv /opt/livecvebench-test-tools/bin/uv \
    && uv python install 3.11.13 \
    && uv venv --python 3.11.13 /opt/livecvebench-test-tools/venv

COPY requirements.txt /tmp/test-tools-requirements.txt
RUN uv pip sync --python /opt/livecvebench-test-tools/venv/bin/python \
    --no-cache --only-binary :all: /tmp/test-tools-requirements.txt

COPY --chmod=755 pytest /opt/livecvebench-test-tools/bin/pytest

FROM scratch
COPY --from=build /opt/livecvebench-test-tools /opt/livecvebench-test-tools
