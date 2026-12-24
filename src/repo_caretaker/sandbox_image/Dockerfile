# One image per repo, built ahead of time: containers started from it have no network.
FROM python:3.13-slim
COPY repo /repo
# Installed from a copy, so build leftovers don't end up among the files the model reads.
# There is no git history in here, so a project that takes its version from git gets a made-up one.
RUN cp -r /repo /tmp/build && SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0 \
    pip install --no-cache-dir pytest /tmp/build && rm -r /tmp/build
USER 65534:65534
WORKDIR /repo
