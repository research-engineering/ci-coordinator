FROM node:24.21.0-trixie-slim@sha256:8ec5d7557396cfe32d21c3f9c13072355ceab22b584578ca4bb28af31120cffe
ENV COREPACK_HOME=/opt/corepack \
    NODE_USE_ENV_PROXY=1 \
    PNPM_HOME=/opt/pnpm \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    PATH=/opt/pnpm:$PATH
WORKDIR /workspace
RUN test "$(node --version)" = v24.21.0 \
    || { echo "Bundled Node version unavailable" >&2; exit 1; }; \
    test "$(corepack --version)" = 0.36.0 \
    || { echo "Bundled Corepack version unavailable" >&2; exit 1; }; \
    mkdir "$COREPACK_HOME" \
    || { echo "Corepack home must be fresh" >&2; exit 1; }; \
    mkdir -p "$PNPM_HOME" && corepack enable \
    && corepack prepare pnpm@12.10.1+sha512.ba40a37eb1a370d60fea8c4cf1d364c13bcccef518e98ad2bcee954f539d38da37458e58261a3fa55e06523450ea0ffff9f497b135be41f2c15c1642bacace6c --activate
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY frontend/package.json ./frontend/package.json
COPY patches ./patches
RUN pnpm install --frozen-lockfile
# Live Debian mirrors drop superseded versions; a dated archive keeps the exact pin available.
RUN printf '%s\n' \
        'Types: deb' \
        'URIs: http://snapshot.debian.org/archive/debian/20261012T000000Z' \
        'Suites: trixie trixie-updates' \
        'Components: main' \
        'Check-Valid-Until: no' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp' \
        '' \
        'Types: deb' \
        'URIs: http://snapshot.debian.org/archive/debian-security/20261012T000000Z' \
        'Suites: trixie-security' \
        'Components: main' \
        'Check-Valid-Until: no' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp' \
        > /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install --yes --no-install-recommends libnss3-tools=2:3.110-1+deb13u4 \
    && pnpm --dir frontend exec playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
COPY frontend ./frontend
WORKDIR /workspace/frontend
ENV HOME=/tmp/browser-home \
    XDG_CACHE_HOME=/tmp/browser-home/.cache \
    XDG_CONFIG_HOME=/tmp/browser-home/.config \
    TMPDIR=/tmp
CMD ["/bin/sh", "-euc", "umask 077; mkdir -p \"$HOME/.pki/nssdb\" \"$XDG_CACHE_HOME\" \"$XDG_CONFIG_HOME\"; certutil -N --empty-password -d \"sql:$HOME/.pki/nssdb\"; certutil -A -d \"sql:$HOME/.pki/nssdb\" -n connected-witness -t C,, -i /fixture/ca.pem; exec pnpm exec playwright test --config connected.playwright.config.ts"]
