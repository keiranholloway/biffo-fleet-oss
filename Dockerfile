# The biffo-fleet container image: the fleet with the no-AWS event source ([events] source = "delivery-log").
# How to run it: docs/operating/container.md. What it protects: docs/security/index.md.
#
# Everything the image holds is pinned: the base images by digest, Debian packages by version from a
# dated snapshot.debian.org archive, `gh` by version and checksum, Claude Code by version. The image
# holds no secret; state, config and credentials all live in the /data volume (the user's HOME).

# Claude Code ships a native binary through npm; Node is needed only to fetch it.
FROM node:24.23.0-trixie-slim@sha256:83079001d4ca6bf276035aa1c7b819b9542fc87a858a4fdc52ccc014bbf92143 AS claude
ARG CLAUDE_CODE_VERSION=2.1.335
RUN npm install --global "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && cd "$(npm root --global)/@anthropic-ai/claude-code" \
    && node install.cjs \
    && cp -L bin/claude.exe /usr/local/bin/claude-native \
    && /usr/local/bin/claude-native --version

FROM python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# The snapshot the base image was built from: apt sees exactly this archive, so the versions stay installable.
# A snapshot's Release files expire within days, so its sources say `Check-Valid-Until: no` (the files are still
# signed). The setting stays in the image: without it `apt-get update` fails in images built FROM this one.
ARG DEBIAN_SNAPSHOT=20261123T000000Z
ARG GIT_VERSION=1:2.47.3-0+deb13u1
ARG OPENSSL_VERSION=3.5.9-1~deb13u1
ARG TINI_VERSION=0.19.0-3+b8
ARG GH_VERSION=2.106.0
ARG GH_SHA256_AMD64=a476449fa9625413c54a3734eded62e9e480e49f421ff08e7f3b3879c059a033
ARG GH_SHA256_ARM64=5e8a0c51e1a8345f36bd0b8bb88604b6a5388df16f3ab3e3b9b6d794fa223a67

RUN set -eu; \
    sed -i \
        -e "s|^URIs: http://deb.debian.org/debian-security\$|URIs: http://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}\nCheck-Valid-Until: no|" \
        -e "s|^URIs: http://deb.debian.org/debian\$|URIs: http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}\nCheck-Valid-Until: no|" \
        /etc/apt/sources.list.d/debian.sources; \
    if grep -q '^URIs: http://deb.debian.org' /etc/apt/sources.list.d/debian.sources; then exit 1; fi; \
    apt-get -o Acquire::Retries=5 update; \
    apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        "git=${GIT_VERSION}" "openssl=${OPENSSL_VERSION}" "tini=${TINI_VERSION}"; \
    rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) sum="${GH_SHA256_AMD64}" ;; \
        arm64) sum="${GH_SHA256_ARM64}" ;; \
        *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    name="gh_${GH_VERSION}_linux_${arch}"; \
    build="$(mktemp -d)"; \
    python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/${name}.tar.gz" "$build/gh.tar.gz"; \
    echo "$sum  $build/gh.tar.gz" | sha256sum -c -; \
    tar -xzf "$build/gh.tar.gz" -C "$build"; \
    install -m 0755 "$build/$name/bin/gh" /usr/local/bin/gh; \
    rm -rf "$build"

# The fleet pushes with plain `git push` and GH_TOKEN in the environment; on a host `gh auth setup-git`
# provides the helper. Agent sessions clear it and get a read-only one instead (consumer/credentials.py).
RUN git config --system 'credential.https://github.com.helper' '!gh auth git-credential'

COPY --from=claude /usr/local/bin/claude-native /usr/local/bin/claude

# The fleet's code, laid out as in a source checkout but with no .git: self-deploy has nothing to
# fast-forward and no `current` symlink to switch, so it is off. Upgrading means a new image.
COPY pyproject.toml LICENSE fleet-bounds.yml /opt/biffo-fleet/
COPY .claude/agents /opt/biffo-fleet/.claude/agents
COPY .claude/settings /opt/biffo-fleet/.claude/settings
COPY .claude/skills /opt/biffo-fleet/.claude/skills
COPY bin /opt/biffo-fleet/bin
COPY consumer /opt/biffo-fleet/consumer
COPY verdict /opt/biffo-fleet/verdict
COPY webhook /opt/biffo-fleet/webhook
# The package manifest includes the AWS ingress module, so the install below needs these files.
COPY deploy/terraform/.terraform.lock.hcl deploy/terraform/main.tf deploy/terraform/outputs.tf deploy/terraform/variables.tf deploy/terraform/versions.tf /opt/biffo-fleet/deploy/terraform/

RUN set -eu; \
    pip install --no-cache-dir --editable /opt/biffo-fleet; \
    python3 -m compileall -q /opt/biffo-fleet; \
    groupadd --gid 10001 fleet; \
    useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /bin/sh fleet; \
    install -d -m 0700 -o fleet -g fleet /data /data/implementer-transcripts; \
    ln -s /data/implementer-transcripts /opt/biffo-fleet/implementer-transcripts

# Claude Code stays at the pinned version.
ENV HOME=/data \
    DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
WORKDIR /data
USER 10001:10001

# tini is PID 1: it forwards SIGTERM to the poller, which drains, and reaps what agents leave behind.
ENTRYPOINT ["/usr/bin/tini", "--", "biffo-fleet"]
CMD ["run"]
