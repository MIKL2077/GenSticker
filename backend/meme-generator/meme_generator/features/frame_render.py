"""Execute offline-authored frame plates and replacement slots; no runtime tracking."""
from io import BytesIO

from PIL import Image, ImageOps

from meme_generator.safe_images import open_image
from .store import root


def render_frames(spec, images, texts=None, *, preview=False, face_blend="replace", _fusion_inputs=None):
    from .expression_driver import animation_states
    from .expression_runtime import placed_layers
    active = spec.frames if not preview and face_blend == 'replace' else ()
    with animation_states(active), placed_layers() as placed:
        return _render_frames(spec, images, texts, preview, face_blend, _fusion_inputs, placed)


def _plates(frame, digest, preview, face_blend):
    directory = root() / 'template_assets'
    shared = not preview and face_blend == 'replace' and frame.asset_format == 'gif' and any(
        layer.expression and layer.expression.reference_format == 'gif'
        and layer.expression.reference_asset == digest for layer in frame.layers
    )
    if shared:
        from .expression_runtime import reference_frames
        yield from reference_frames(str(directory), digest)
        return
    with open_image(directory / (digest + '.' + frame.asset_format)) as source:
        count = getattr(source, 'n_frames', 1)
        if count > 40 or source.width * source.height * count > 8_000_000:
            raise ValueError('source timeline exceeds frame budget')
        for index in range(min(count, frame.source_index + 1) if preview else count):
            source.seek(index)
            yield source.convert('RGBA')


def _render_frames(spec, images, texts, preview, face_blend, _fusion_inputs, placed):
    from .declarative import _render_static
    frames, durations = [], []
    fusion_inputs={} if _fusion_inputs is None else _fusion_inputs
    decoded = {}
    for frame in spec.frames:
        digest=frame.reference_asset if preview and frame.reference_asset else frame.asset
        cache_key=(digest,frame.asset_format)
        if cache_key not in decoded:
            timeline=[]
            for plate in _plates(frame, digest, preview, face_blend):
                if plate.size != (spec.width, spec.height):
                    raise ValueError('source frame size mismatch')
                if plate.getchannel('A').getextrema()[0] < 255:
                    plate = Image.alpha_composite(Image.new('RGBA', plate.size, spec.background), plate)
                timeline.append(plate)
            decoded[cache_key]=timeline
        if frame.source_index>=len(decoded[cache_key]):raise ValueError('source frame index missing')
        base=decoded[cache_key][frame.source_index]
        result = None
        if preview or not frame.layers:
            result=base.convert('RGB')
        elif face_blend == 'replace' and frame.asset_format == 'gif' and len(frame.layers) in (2, 4):
            from .expression_runtime import reference_frames, render_pair
            reference = None
            if any(layer.expression and layer.expression.driver
                   and layer.expression.driver.method == 'geometry-eye-v4'
                   and layer.expression.reference_format == 'gif'
                   and layer.expression.reference_asset == digest for layer in frame.layers):
                # Some motions depend on the uncomposited GIF, including RGB under alpha.
                reference = reference_frames(str(root() / 'template_assets'), digest)[frame.source_index]
            result = render_pair(base, frame, images, fusion_inputs, reference=reference)
        if result is None:
            static = spec.model_copy(update={'frames': [], 'layers': frame.layers, 'background_prepared': True})
            # Keep plates lossless until the final image/GIF encoding.
            result = _render_static(static, images, texts, preview=False, _transparent=True,
                                    _base=base, _reference=base, face_blend=face_blend,
                                    _fusion_inputs=fusion_inputs, _return_image=True).convert('RGB')
        frames.append(result)
        durations.append(frame.duration_ms)
        if preview:break
    if len(frames) == 1:
        output = BytesIO()
        frames[0].save(output, 'PNG')
        output.seek(0)
        return output
    driven = face_blend == 'replace' and any(
        layer.expression and layer.expression.driver for frame in spec.frames for layer in frame.layers
    )
    boxes = palette_regions(spec, placed) if driven else None
    return encode_timeline(frames, durations, driven=driven, face_boxes=boxes,
                           keep_indexed=bool(driven and fusion_inputs.get('worker_preview')))


def palette_regions(spec, placed=None):
    """Reserve extra samples only for a single small, driven animal face."""
    area = spec.width * spec.height
    if area < 192 * 192 or (placed is not None and len(placed) != len(spec.frames)):
        return None
    boxes = []
    for i, frame in enumerate(spec.frames):
        if frame.asset_format != 'gif':
            return None
        faces = [layer for layer in frame.layers if layer.type == 'face']
        if len(faces) != 1:
            return None
        layer = faces[0]
        if not layer.expression or layer.expression.domain != 'animal' or not layer.expression.driver:
            return None
        if placed is not None and placed[i] is not layer.expression:
            return None
        x, y, w, h = layer.box
        if 4 * w * h > area:
            return None
        boxes.append((x, y, x+w, y+h))
    return boxes


def encode_timeline(frames, durations, *, driven, keep_indexed=False, face_boxes=None):
    if driven:
        from .animation import shared_palette
        # 40² full-frame plus 20² face samples stay below the usual 48²
        # budget. Retry the normal grid on motion loss, outliers or oversize.
        for regions in ((face_boxes, None) if face_boxes else (None,)):
            indexed = shared_palette(frames, colors=256, edge=40 if regions else 48,
                                     face_boxes=regions)
            if not indexed:
                continue
            output = _encode_gif(indexed, durations, shared=True, keep_indexed=keep_indexed)
            if output.getbuffer().nbytes <= 4 * 1024 * 1024:
                return output
    columns = min(8, len(frames))
    rows = (len(frames) + columns - 1) // columns
    swatch = Image.new('RGB', (128 * columns, 128 * rows), 'white')
    for index, frame in enumerate(frames):
        swatch.paste(ImageOps.contain(frame, (128, 128)), ((index % columns) * 128, (index // columns) * 128))
    palette = swatch.quantize(colors=256)
    indexed = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames]
    output = _encode_gif(indexed, durations)
    if output.getbuffer().nbytes > 4 * 1024 * 1024:
        raise ValueError('authored animation output too large')
    return output


def _encode_gif(indexed, durations, *, shared=False, keep_indexed=False):
    if shared:
        from .animation import IndexedGif, encode_shared
        encoded = encode_shared(indexed, durations)
        if encoded is not None:
            if keep_indexed and 3 <= len(indexed) <= 40:
                return IndexedGif(encoded.getvalue(), indexed, durations)
            return encoded
    output = BytesIO()
    indexed[0].save(output, 'GIF', save_all=True, append_images=indexed[1:], duration=durations,
                    loop=0, optimize=False, disposal=1, palette=bytes(indexed[0].getpalette()))
    output.seek(0)
    return output
