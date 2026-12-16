#!/usr/bin/env bash
# Build a minimal, auditable context. Never include a workspace, .env or state volumes.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=${1:?Supply an unused absolute path to the output directory}
case "$dest" in /*) ;; *) echo "Expected absolute path" >&2; exit 2 ;; esac
mkdir -m 700 "$dest"
mkdir -p "$dest/meme_generator/features" "$dest/template_batches"
src=backend/meme-generator/meme_generator
for file in account.py \
            app.py \
            safe_images.py \
            features/animation.py \
            features/content_safety.py \
            features/declarative.py \
            features/driver_detail.py \
            features/driver_lips.py \
            features/driver_mesh.py \
            features/driver_timing.py \
            features/export.py \
            features/expression_driver.py \
            features/expression_runtime.py \
            features/frame_render.py \
            features/lifecycle.py \
            features/livegif.py \
            features/recommend.py \
            features/recommendation.py \
            features/storage.py \
            features/studio.py \
            features/template_pack.py \
            features/traffic.py \
            features/vision.py \
            features/worker.py; do
    cp "$src/$file" "$dest/meme_generator/$file"
done
cp "$src/features/_pixels.c" "$dest/"
cp deploy/backend-20261216-local-image.Dockerfile deploy/fusion-20261216-r9.templates.sha256 "$dest/"
cp tools/qa/benchmark_fusion.py tools/qa/build_fusion_pack.py "$dest/"
batches=${TEMPLATE_BATCHES:-"$src/features/template_batches"}
while read -r digest name || [[ -n "$name" ]]; do
    [[ "$name" =~ ^20261030-tenor-approved[-0-9r]+\.json$ ]]
    cp "$batches/$name" "$dest/template_batches/$name"
done < "$dest/fusion-20261216-r9.templates.sha256"
cd "$dest/template_batches"
if command -v sha256sum >/dev/null; then
    sha256sum -c ../fusion-20261216-r9.templates.sha256
else
    shasum -a 256 -c ../fusion-20261216-r9.templates.sha256
fi
