# Postgres 15 + PostGIS 3 built from the official postgres image and PGDG Debian packages.
# Why not postgis/postgis: it publishes amd64 only, so on Apple Silicon it runs under emulation.
FROM postgres:15-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-15-postgis-3 \
 && rm -rf /var/lib/apt/lists/*
