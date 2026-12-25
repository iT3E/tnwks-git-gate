# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# The git gate of the tnwks agents: stock git http-backend behind a small
# Python server (gate/server.py), with a pre-receive hook (gate/hook.py) that
# checks each push and forwards it to GitHub. Both use the standard library
# only, so the image adds git and nothing from PyPI. Nothing of a deployment
# is in it: no token, no allow list, no denylist. README.md has the settings.
#
# The base is a tag and its digest, and Renovate moves both in one PR.
FROM docker.io/library/python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

# git, for http-backend, the mirrors and the forward to the upstream. The
# base has ca-certificates already; the install keeps them if it ever drops
# them.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends git ca-certificates; \
    rm -rf /var/lib/apt/lists/*

# A user with no login and no home. The gate writes only under GATE_DATA (a
# volume) and reads the token, the allow list and the denylist from mounts.
RUN useradd --system --uid 10001 --user-group --no-create-home \
      --home-dir /nonexistent --shell /usr/sbin/nologin gate

# The code, owned by root and read-only to the gate. No file needs the
# executable bit: the server writes the hook into each mirror and runs the
# credential helper with sh.
WORKDIR /app
COPY gate/ /app/gate/

USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python3", "-I", "/app/gate/server.py"]
