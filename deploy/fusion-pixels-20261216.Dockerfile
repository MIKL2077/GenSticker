FROM python:3.12-slim-bookworm
RUN apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=15 update \
 && apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=15 install -y --no-install-recommends gcc libc6-dev \
 && gcc --version && python3 -V
