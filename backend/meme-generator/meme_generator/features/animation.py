"""Keep animated template results animated; small previews retain timing."""
from contextlib import nullcontext
import math
from io import BytesIO

import numpy as np
from PIL import GifImagePlugin, Image, ImageChops, ImageSequence

from meme_generator.safe_images import open_image

try:
    from . import _pixels
except ImportError:
    _pixels = None


class IndexedGif(BytesIO):
    """A worker-only, one-use shortcut for an unmodified GIF we just encoded."""

    def __init__(self, raw, frames, durations):
        super().__init__(raw)
        self._source = raw, frames, durations

    def take_source(self):
        source, self._source = self._source, None
        if source is not None and self.getvalue() == source[0]:
            return source
        return None


def encode_shared(frames, durations, loop=0):
    """Write opaque, identically indexed frames without reindexing every palette."""
    if not hasattr(GifImagePlugin, 'getheader') or not hasattr(GifImagePlugin, 'getdata'):
        return None
    if len(frames) < 2 or len(durations) != len(frames):
        return None
    first = frames[0]
    if first.mode != 'P' or not first.palette:
        return None
    palette = first.palette.palette
    boxes = [(0, 0, *first.size)]
    for index, frame in enumerate(frames):
        if (frame.mode != 'P' or frame.size != first.size or not frame.palette
                or frame.palette.palette != palette or 'transparency' in frame.info):
            return None
        if index:
            box = ImageChops.subtract_modulo(frame, frames[index - 1]).getbbox()
            if not box:
                # Pillow merges duplicate frames before rounding their duration.
                return None
            boxes.append(box)
    header, _ = GifImagePlugin.getheader(first.copy(), info={'loop': loop, 'optimize': False})
    stream = BytesIO()
    stream.writelines(header)
    for frame, box, duration in zip(frames, boxes, durations):
        patch = frame if box == boxes[0] else frame.crop(box)
        stream.writelines(GifImagePlugin.getdata(patch, offset=box[:2], duration=duration, disposal=1))
    stream.write(b';')
    stream.seek(0)
    return stream


def _histogram_palette(frames, indexed):
    """Refine each palette entry and check the maximum error for each channel."""
    if _pixels is not None:
        pairs = ((mapped.tobytes(), frame.tobytes()) for frame, mapped in zip(frames, indexed))
        return _pixels.refine(pairs)
    import cv2

    # One 768 KiB workspace per animation. For up to 2**24 pixels even the
    # most frequent bin is an exactly representable float32 integer.
    hist = np.zeros((3, 256, 256), np.float32)
    for frame, mapped in zip(frames, indexed):
        images = [np.asarray(mapped), np.asarray(frame)]
        for channel, plane in enumerate(hist):
            cv2.calcHist(images, [0, channel + 1], None, [256, 256],
                         [0, 256, 0, 256], plane, accumulate=True)
    counts = hist[0].sum(axis=1, dtype=np.float64)
    levels = np.arange(256, dtype=np.float64)
    sums = np.einsum('cik,k->ic', hist, levels)
    refined = np.rint(sums / np.maximum(counts[:, None], 1))
    # A channel error over 96 anywhere has the same effect as the old
    # per-frame RGB difference check, including a single outlying pixel.
    for channel, plane in enumerate(hist):
        error = np.abs(levels - refined[:, channel, None])
        if np.any((plane > 0) & (error > 96)):
            return None
    return _table(refined, counts)


def _table(refined, counts):
    length = max(2, int(np.flatnonzero(counts)[-1]) + 1)
    return refined[:length].astype(np.uint8).tobytes()


def _direct_palette(frames, indexed):
    counts = np.zeros(256, np.int64)
    sums = np.zeros((256, 3), np.float64)
    for frame, mapped in zip(frames, indexed):
        labels = np.asarray(mapped, dtype=np.intp).ravel()
        counts += np.bincount(labels, minlength=256)
        for channel, plane in enumerate(frame.split()):
            sums[:, channel] += np.bincount(labels, np.asarray(plane).ravel(), minlength=256)
    return _table(np.rint(sums / np.maximum(counts[:, None], 1)), counts)


def palette_swatch(frames, edge, face_boxes=None):
    """Use the same sample weight for each frame, including moving face boxes."""
    if face_boxes is not None and (len(face_boxes) != len(frames) or edge % 4):
        raise ValueError('invalid palette sample layout')
    extra = edge // 4 if face_boxes is not None else 0
    stride = edge + extra
    swatch = Image.new('RGB', (edge, stride * len(frames)))
    for index, frame in enumerate(frames):
        start = index * stride
        swatch.paste(frame.resize((edge, edge), Image.Resampling.NEAREST), (0, start))
        if face_boxes is not None:
            # Pack a half-width square below each full-frame sample, without
            # blank padding that would consume palette entries.
            side = edge // 2
            face = frame.resize((side, side), Image.Resampling.NEAREST, box=face_boxes[index])
            swatch.paste(face.crop((0, 0, side, extra)), (0, start+edge))
            swatch.paste(face.crop((0, extra, side, side)), (side, start+edge))
    return swatch


def shared_palette(frames, *, colors, edge, face_boxes=None):
    """Fit a common palette to samples, then refine each color from all assigned pixels."""
    swatch = palette_swatch(frames, edge, face_boxes)
    palette = swatch.quantize(colors=colors)
    indexed = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames]
    pixels = sum(frame.width * frame.height for frame in frames)
    threshold = 1 if _pixels is not None else 400_000
    histogram = threshold <= pixels <= 2**24 and all(frame.mode == 'RGB' for frame in frames)
    if histogram:
        try:
            table = _histogram_palette(frames, indexed)
        except ImportError:
            # Preview generation is also used in deployments without OpenCV.
            histogram = False
    if not histogram:
        table = _direct_palette(frames, indexed)
    if table is None:
        return None
    for index, mapped in enumerate(indexed):
        mapped.putpalette(table)
        if not histogram:
            difference = ImageChops.difference(frames[index], mapped.convert('RGB'))
            if any(high > 96 for _, high in difference.getextrema()):
                return None
        if index and mapped == indexed[index - 1] and frames[index] != frames[index - 1]:
            return None
    return indexed


def gif_frames(original, edge=192, max_frames=40):
    if original.n_frames > 240 or original.width * original.height > 8_000_000:
        raise ValueError('animated result too large')
    stride = max(1, math.ceil(original.n_frames / max_frames))
    shared = edge == 192 and 3 <= math.ceil(original.n_frames / stride) <= 40
    frames, durations = [], []
    for index, frame in enumerate(ImageSequence.Iterator(original)):
        duration = max(20, min(10000, int(frame.info.get('duration', 100))))
        if index % stride:
            durations[-1] += duration
            continue
        image = frame.convert('RGBA')
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        background = Image.new('RGBA', image.size, 'white')
        background.alpha_composite(image)
        rgb = background.convert('RGB')
        frames.append(rgb if shared else rgb.quantize(colors=96))
        durations.append(duration)
    if shared:
        frames = preview_palette(frames)
    return frames, durations


def preview_palette(frames):
    return shared_palette(frames, colors=120, edge=56) or [frame.quantize(colors=96) for frame in frames]


def save_gif(frames, durations, target, loop=0):
    table = frames[0].getpalette()
    shared = len(frames) >= 3 and all(frame.getpalette() == table for frame in frames[1:])
    if shared:
        encoded = encode_shared(frames, durations, loop)
        if encoded is not None:
            target.write(encoded.getvalue())
            return
    options = {'palette': bytes(table)} if shared else {}
    frames[0].save(target, 'GIF', save_all=True, append_images=frames[1:], duration=durations,
                   loop=loop, optimize=not shared, disposal=1 if shared else 2, **options)


def encode_result(output):
    full = BytesIO()
    preview = BytesIO()
    output.seek(0)
    if isinstance(output, IndexedGif) and (source := output.take_source()) is not None:
        raw, indexed, durations = source
        frames = []
        for frame in indexed:
            # Opaque indexed frames already represent the complete displayed canvas.
            image = frame.convert('RGB')
            # Original template metadata (e.g. its palette background index)
            # is not part of the white preview canvas.
            image.info.clear()
            image.thumbnail((192, 192), Image.Resampling.LANCZOS, reducing_gap=None)
            frames.append(image)
        times = [duration // 10 * 10 for duration in durations]
        save_gif(preview_palette(frames), times, preview)
        return 'gif', raw, preview.getvalue()
    with open_image(output) as original:
        if getattr(original, 'is_animated', False):
            loop = original.info.get('loop', 0)
            frames, durations = gif_frames(original)
            save_gif(frames, durations, preview, loop)
            output.seek(0)
            raw = output.read()
            if original.format == 'GIF' and len(raw) <= 8 * 1024 * 1024:
                return 'gif', raw, preview.getvalue()
            original.seek(0)
            frames, durations = gif_frames(original, 512, 120)
            save_gif(frames, durations, full, loop)
            return 'gif', full.getvalue(), preview.getvalue()
        frame = original.convert('RGB')
        frame.thumbnail((1024, 1024))
        frame.save(full, 'JPEG', quality=88)
        frame.thumbnail((256, 256))
        frame.save(preview, 'JPEG', quality=75)
        return 'jpg', full.getvalue(), preview.getvalue()


def save_result_files(output, directory, slot, user_id=None):
    from .storage import write_guard

    extension, full, thumbnail = encode_result(output)
    path = directory / f'{slot}.{extension}'
    preview = directory / f'{slot}-preview.{extension}'
    guard = write_guard(user_id, len(full) + len(thumbnail)) if user_id else nullcontext()
    with guard:
        path.write_bytes(full)
        preview.write_bytes(thumbnail)
    return path, preview
