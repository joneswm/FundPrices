# The scraper beside a consumer (SPEC-015). Build from the repository's root:
#
#     docker build -f sidecar/Dockerfile -t fundprices-sidecar .
#
# How to run it, and how to update the digest and the lock, is in README.md.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

# Every package is the one the lock names, by hash, and a built one: no package's own
# build code runs here.
COPY sidecar/requirements.lock /app/sidecar/requirements.lock
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
        --require-hashes --only-binary :all: -r /app/sidecar/requirements.lock

COPY scrape_fund_price.py /app/scrape_fund_price.py
COPY sidecar/sidecar.py /app/sidecar/sidecar.py

# A new named volume takes this directory's owner, so the program can write there. The
# requests directory is the consumer's to own, and is not made here.
RUN mkdir /fundprices && chown 10001:10001 /fundprices

USER 10001:10001
WORKDIR /tmp
CMD ["python", "-I", "-B", "/app/sidecar/sidecar.py"]
