# PostgreSQL 16 with pgvector for Phase 4 retrieval.
# Same base image as before (postgres:16-bookworm), so the PostgreSQL major version and
# glibc collations match the existing data volume. Only the pgvector package is added.
FROM postgres:16-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-16-pgvector=0.8.7-2.pgdg12+1 \
 && rm -rf /var/lib/apt/lists/*
