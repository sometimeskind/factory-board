FROM python:3.15-slim AS build

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY factory_board/ /build/factory_board/
COPY pyproject.toml requirements.txt /build/
RUN pip install --no-cache-dir -r /build/requirements.txt /build

FROM python:3.15-slim AS prod

COPY --from=build /opt/venv /opt/venv
# The migrations ship with the image; `python -m factory_board migrate` applies them.
COPY migrations/ /app/migrations/
ENV PATH=/opt/venv/bin:$PATH \
    FACTORY_BOARD_MIGRATIONS_DIR=/app/migrations
WORKDIR /app
# The commit the image is built from, which result_schemas reports (homelab#4117). Built
# without the argument, it is empty and the board reports none.
ARG FACTORY_BOARD_REVISION=""
ENV FACTORY_BOARD_REVISION=$FACTORY_BOARD_REVISION

# Non-root; the pod also sets runAsNonRoot and a read-only root filesystem.
USER 65532:65532
CMD ["python", "-m", "factory_board", "migrate"]

# Lint, type check and tests, on the Python the image runs.
FROM prod AS dev
USER root
COPY requirements-dev.txt /tmp/requirements-dev.txt
RUN pip install --no-cache-dir -r /tmp/requirements-dev.txt
COPY pyproject.toml /app/
COPY factory_board/ /app/factory_board/
COPY tests/ /app/tests/
# The roles for a throwaway database; the tests apply them. Not in the production image.
COPY dev/ /app/dev/
ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider"]
