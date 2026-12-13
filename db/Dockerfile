# PostgreSQL 16 with pgvector for Phase 4 retrieval.
# Same base image as before (postgres:16-bookworm), so the PostgreSQL major version and
# glibc collations match the existing data volume. Only the pgvector package is added.

# ---- gosu, rebuilt from pinned upstream source with a patched Go toolchain ----------------------------------
# The stock image's /usr/local/bin/gosu is the official gosu 1.20 release, built with Go 1.24.6. The container
# scan (2026-12-13) reports 26 HIGH/CRITICAL Go standard-library CVEs in it, fixed in Go 1.24.11 to 1.27.3, and
# no newer official gosu release exists. So the same upstream gosu 1.20 source (commit and tarball checksum
# pinned; dependency checksums verified by go.sum and the Go checksum database) is compiled with Go 1.27.5,
# using upstream's flags (static, CGO off). Only the binary is copied below; the compiler stays in this stage.
# Refresh: docs/OPERATIONS.md, "Container image scanning" > "Refreshing gosu".
FROM golang:1.27.5-bookworm@sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f AS gosu-build
ARG GOSU_VERSION=1.20
ARG GOSU_COMMIT=29b939aa5bd4dc588af765b8248f6e39150d2565
ARG GOSU_SOURCE_SHA256=2b70da8a5480fafedc16bb1fc91b572f064d03df736cbd91a616af2f1b66ab51
# GOTOOLCHAIN=local: never switch to another Go version; -mod=readonly: build only what go.mod/go.sum pin.
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS=-mod=readonly
RUN set -eux; \
    curl -fsSL -o /tmp/gosu.tar.gz "https://github.com/tianon/gosu/archive/${GOSU_COMMIT}.tar.gz"; \
    echo "${GOSU_SOURCE_SHA256}  /tmp/gosu.tar.gz" | sha256sum -c -; \
    mkdir /src; tar -xzf /tmp/gosu.tar.gz -C /src --strip-components=1; \
    cd /src; \
    grep -q "\"${GOSU_VERSION}\"" version.go; \
    go mod download; go mod verify; \
    go build -v -trimpath -buildvcs=false -ldflags '-d -w' -o /out/gosu .; \
    go version -m /out/gosu | tee /out/gosu.buildinfo; \
    grep -q "go1.27.5" /out/gosu.buildinfo; \
    /out/gosu --version | grep -q "^${GOSU_VERSION} (go1.27.5 "

FROM postgres:16-bookworm
# Replace the stock gosu (same version, same path) so the stock docker-entrypoint.sh and its privilege drop
# ("exec gosu postgres ...") are unchanged. The check runs it once as an unprivileged user.
COPY --from=gosu-build /out/gosu /usr/local/bin/gosu
RUN set -eux; chmod 0755 /usr/local/bin/gosu; gosu --version; gosu nobody true
# The --only-upgrade line applies Debian 12 security updates the base image does not include yet (container
# scan, 2026-12-13; docs/OPERATIONS.md, "Container image scanning"): util-linux (CVE-2026-53613), glibc minor
# security release (CVE-2026-136270; same 2.36 series, no collation change), PAM (CVE-2025-6020), zstd
# (CVE-2026-124851) and zlib (CVE-2026-85091). Only these packages; drop them once the base image has them.
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-16-pgvector=0.8.7-2.pgdg12+1 \
 && apt-get install -y --no-install-recommends --only-upgrade \
      bsdutils libblkid1 libfdisk1 libmount1 libsmartcols1 libuuid1 mount util-linux util-linux-extra \
      libc6 libc-bin libc-l10n locales libpam-modules libpam-modules-bin libpam-runtime libpam0g \
      libzstd1 zstd zlib1g \
 && rm -rf /var/lib/apt/lists/*
