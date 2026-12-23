# Molt verification environment: one pinned dependency closure, no repository code.
#
# Built by molt.verification.environment.DockerBackend from a tar stream that holds
# only this file, run_setup.py, requirements.txt and setup_commands.json. The recipe
# is static: per-repository values arrive as BASE_IMAGE or as data files, never as
# generated Dockerfile text. This build is the only step with network access.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INPUT=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd --gid 10001 molt \
 && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/molt --shell /usr/sbin/nologin molt \
 && mkdir -p /work /probe

COPY run_setup.py setup_commands.json /opt/molt/
RUN python /opt/molt/run_setup.py

# Wheels are collected first and hashed, then installed with no index, so the
# installed files are exactly the recorded ones. site-packages stays root-owned:
# the unprivileged runtime user cannot replace an installed dependency.
COPY requirements.txt /opt/molt/
RUN python -m pip wheel --no-cache-dir --index-url https://pypi.org/simple \
        --wheel-dir /opt/molt/wheels --requirement /opt/molt/requirements.txt \
 && (cd /opt/molt/wheels && sha256sum -- *.whl) > /opt/molt/wheels.sha256 \
 && python -m pip install --no-cache-dir --no-index --find-links /opt/molt/wheels \
        --requirement /opt/molt/requirements.txt

ENV PIP_NO_INDEX=1 \
    PIP_FIND_LINKS=/opt/molt/wheels \
    PATH=/home/molt/.local/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin

USER 10001:10001
WORKDIR /work
