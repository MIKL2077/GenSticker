FROM local/gensticker-pixel-build:20261216-1 AS compiler
COPY _pixels.c /tmp/_pixels.c
RUN gcc -std=c11 -O3 -fPIC -shared -ffp-contract=off -fno-fast-math \
    -Wall -Wextra -Werror -Wno-unused-parameter -fstack-protector-strong \
    -Wl,-z,relro,-z,now -I"$(python3 -c 'import sysconfig; print(sysconfig.get_path("include"))')" \
    /tmp/_pixels.c -o /tmp/_pixels.so

FROM mikl2077/gensticker-backend:20261110 AS runtime
COPY --chown=10001:10001 meme_generator/ /opt/gensticker-runtime/meme-generator/meme_generator/
COPY --from=compiler --chmod=0555 /tmp/_pixels.so /opt/gensticker-runtime/meme-generator/meme_generator/features/_pixels.so

FROM runtime AS compile
COPY build_fusion_pack.py benchmark_fusion.py fusion-20261216-r9.templates.sha256 /tmp/qa/
RUN --mount=type=bind,source=template_batches,target=/tmp/batches,ro \
    cd /tmp/batches && sha256sum -c /tmp/qa/fusion-20261216-r9.templates.sha256 && \
    PYTHONPATH=/opt/gensticker-runtime/meme-generator PYTHONDONTWRITEBYTECODE=1 HOME=/tmp \
    python /tmp/qa/build_fusion_pack.py /tmp/plates.zip /tmp/batches --expected 35 && \
    echo "51f453a80e3b11229c63e838a5dacf0f015657119782288c64be41b0c5797b04  /tmp/plates.zip" | sha256sum -c -

FROM runtime
ARG SOURCE_REVISION
LABEL org.opencontainers.image.version="20261216-local-image.1" \
      org.opencontainers.image.source="https://github.com/MIKL2077/GenSticker" \
      org.opencontainers.image.revision=$SOURCE_REVISION
COPY --from=compile --chmod=0444 /tmp/plates.zip /opt/gensticker-runtime/plates.zip
ENV GENSTICKER_TEMPLATE_PACK=/opt/gensticker-runtime/plates.zip
