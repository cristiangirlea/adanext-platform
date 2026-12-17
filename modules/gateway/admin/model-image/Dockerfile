FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

FROM base AS dependencies
COPY wheels/ /wheels/
COPY requirements.txt /
RUN python -I -B -m pip --isolated install --disable-pip-version-check --no-cache-dir \
    --no-index --find-links=/wheels --require-hashes --only-binary=:all: \
    --no-compile --target=/runtime -r /requirements.txt

FROM base
COPY --from=dependencies /runtime/ /usr/local/lib/python3.12/site-packages/
COPY runtime/ /usr/local/lib/python3.12/site-packages/
USER 65532:65532
ENTRYPOINT ["python", "-I", "-B", "-m", "modules.gateway.admin.model_service"]
CMD ["/config/service.toml"]
