# ── build: venv + toolchain (C exts) + void42 CA + vendored deps ──────────────
FROM cgr.void42.internal/chainguard/python:latest-dev@sha256:c9e227728a89287915761e95a34202b24a1d0f025fba002b28541ce8d0c8ef25 AS build
USER root
ENV PIP_INDEX_URL=https://nexus.void42.internal/repository/pypi-proxy/simple/ \
    PIP_TRUSTED_HOST=nexus.void42.internal
RUN apk add --no-cache build-base
COPY void42-ca.crt /tmp/void42-ca.crt
RUN cat /tmp/void42-ca.crt >> /etc/ssl/certs/ca-certificates.crt
# DB-IP IP to City Lite (CC BY 4.0) for the reader's region in search, pinned
# by month and checksum and fetched through Nexus (scripts/fetch_dbip_city.py
# says why and how to move to a newer month). Before the venv, so the layer
# stays cached until the month changes.
ARG DBIP_CITY_MONTH=2026-11
ARG DBIP_CITY_SHA256=b69c625515f636ac92112b71df26bb92a5748f648c79bad124ecd9ba1c97bf4a
COPY scripts/fetch_dbip_city.py /tmp/fetch_dbip_city.py
RUN mkdir -p /geoip \
 && python /tmp/fetch_dbip_city.py "$DBIP_CITY_MONTH" "$DBIP_CITY_SHA256" /geoip/dbip-city-lite.mmdb
RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY vendor/*.whl /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/*.whl
COPY vendor/gmr-event-schemas/ /tmp/gmr-event-schemas/
COPY vendor/gmr-events/        /tmp/gmr-events/
RUN pip install --no-cache-dir /tmp/gmr-event-schemas /tmp/gmr-events
# edgartools reads the interpreter version with int() on every dotted part of
# sys.version (edgar/core.py). The Chainguard python:latest build of
# 2026-09-14 reports "3.14.7+", so `import edgar` raised ValueError and every
# EDGAR-backed endpoint (company fundamentals) failed. Read sys.version_info
# instead, and import edgar here so a base image that breaks it again fails
# the build rather than the fundamentals pages.
RUN core="$(python -c 'import importlib.util as u; print(u.find_spec("edgar").submodule_search_locations[0])')/core.py" \
 && if grep -qF "tuple(map(int, sys.version.split()[0].split('.')))" "$core"; then \
      sed -i "s/tuple(map(int, sys.version.split()\[0\].split('.')))/tuple(sys.version_info[:3])/" "$core"; \
    fi \
 && python -c "import edgar"
# The runtime needs the packages in the venv, not the tool that installed
# them: pip in a runtime image fetches and installs code (docker-build-sign
# checks runtime images for it).
RUN pip uninstall -y pip

# ── runtime: distroless; app runs from /app via `python -m src.api.run` ───────
FROM cgr.void42.internal/chainguard/python:latest@sha256:5ead6b6baafa42750708f927b9caf2d724b8cefe436c95eec76de4deb678c429
WORKDIR /app
COPY --from=build /venv /venv
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
# The same check against the runtime interpreter, which is what serves requests.
RUN ["/venv/bin/python", "-c", "import edgar"]
ENV PATH="/venv/bin:$PATH" \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
COPY vendor/geoip/dbip-country-lite.mmdb /app/vendor/geoip/dbip-country-lite.mmdb
COPY --from=build /geoip/dbip-city-lite.mmdb /app/vendor/geoip/dbip-city-lite.mmdb
COPY vendor/crawler_ranges/ /app/vendor/crawler_ranges/
COPY src/ ./src/
COPY data/ ./data/
COPY scripts/ ./scripts/
COPY main.py .
USER 65532
EXPOSE 8000
ENTRYPOINT ["/venv/bin/python", "-m", "src.api.run"]
CMD ["--verbosity", "3"]
