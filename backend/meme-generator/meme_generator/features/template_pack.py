"""Optional, immutable decoded assets for public templates. Never store request pixels."""
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
from stat import S_ISREG
from struct import Struct
from zipfile import BadZipFile, ZIP_STORED, ZipFile

import numpy as np
from PIL import Image

HEADER = Struct('<III')
GIF_HEADER = Struct('<IIII')
MAX_PIXELS = 8_000_000


def jaw_plate(recipe):
    driver = getattr(recipe, 'driver', None)
    if not driver or driver.method not in ('ganimation-emotionnet-v1', 'ganimation-mouth-eye-v3'):
        return False
    # Avoid retouching ordinary neutral, eye or smile tracks.
    return not driver.aus[8] and max(driver.aus[12], driver.aus[14], driver.aus[15]) > 0


def patch_key(size, overlay, recipe):
    fields = (size, overlay.box, overlay.value, recipe.base_asset, recipe.mask_asset, jaw_plate(recipe))
    return 'v3/patch/' + hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


def gif_key(digest):
    return 'v2/gif/' + digest


def png_key(digest, mode):
    return 'v1/png/' + mode + '/' + digest


@lru_cache(maxsize=1)
def _open(path):
    try:
        return ZipFile(path, 'r')
    except (BadZipFile, OSError):
        return None


def _read(key, directory, sources, limit):
    path = os.getenv('GENSTICKER_TEMPLATE_PACK')
    if not path:
        return None
    archive = _open(path)
    if archive is None:
        return None
    try:
        info = archive.getinfo(key)
        if info.compress_type != ZIP_STORED or not 0 < info.file_size <= limit:
            return None
        # Honor changes or removal of authoritative assets even if a template
        # still points to a previously approved digest.
        for digest, suffix in sources:
            with (Path(directory) / (digest + suffix)).open('rb') as stream:
                stat = os.fstat(stream.fileno())
                if not S_ISREG(stat.st_mode) or not 0 < stat.st_size <= 64 * 1024 * 1024:
                    return None
                if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                    return None
        return archive.read(info)  # verifies each record's CRC
    except (KeyError, OSError, BadZipFile, EOFError, RuntimeError):
        return None


def timeline(directory, digest):
    data = _read(gif_key(digest), directory, [(digest, '.gif')], GIF_HEADER.size + MAX_PIXELS * 4)
    if not data or len(data) < GIF_HEADER.size:
        return None
    width, height, count, background = GIF_HEADER.unpack_from(data)
    stride = width * height * 4
    if not (0 < count <= 40 and stride and background <= 256
            and len(data) == GIF_HEADER.size + count * stride):
        return None
    body = memoryview(data)[GIF_HEADER.size:]
    frames = []
    for start in range(0, len(body), stride):
        frame = Image.frombuffer('RGBA', (width, height), body[start:start+stride], 'raw', 'RGBA', 0, 1)
        # Pillow carries this palette index into the final GIF header even
        # though the displayed RGBA pixels are identical without it.
        if background < 256:
            frame.info['background'] = background
        frames.append(frame)
    return tuple(frames)


def patch(directory, size, overlay, recipe):
    _, _, w, h = overlay.box
    if not os.getenv('GENSTICKER_TEMPLATE_PACK') or min(w, h) <= 0 or w * h > MAX_PIXELS:
        return None
    sources = [(key, '.png') for key in (overlay.value, recipe.base_asset, recipe.mask_asset)]
    data = _read(patch_key(size, overlay, recipe), directory, sources, w * h * 4)
    if data and len(data) == w * h * 4:
        return np.frombuffer(data, np.uint8).reshape(h, w, 4)
    return None


def png(directory, digest, mode):
    if mode not in ('RGB', 'L'):
        return None
    channels = len(mode)
    data = _read(png_key(digest, mode), directory, [(digest, '.png')], HEADER.size + MAX_PIXELS * channels)
    if not data or len(data) < HEADER.size:
        return None
    width, height, depth = HEADER.unpack_from(data)
    if not width or not height or channels != depth or len(data) != HEADER.size + width * height * depth:
        return None
    shape = (height, width, depth) if depth > 1 else (height, width)
    return np.frombuffer(data, np.uint8, offset=HEADER.size).reshape(shape)
