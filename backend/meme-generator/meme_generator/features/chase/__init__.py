"""Built-in festival chase templates. Only scene assets ship with the service."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image

from ..store import connect, root

DIRECTORY = Path(__file__).parent
SCENES = {
    'auto_chase_v3_' + item['id']: item
    for item in json.loads((DIRECTORY / 'scenes.json').read_text(encoding='utf-8'))
}
RANK = {key: index for index, key in enumerate(SCENES, 1)}


def rank(key):
    return RANK.get(key, len(RANK) + 1)


def pin(cards):
    """Preserve all organic metrics and the relative order of unpinned cards."""
    for card in cards:
        if card['key'] in RANK:
            card['pin_order'] = RANK[card['key']]
    cards.sort(key=lambda item: rank(item['key']))


def _png(image):
    buf = BytesIO()
    image.save(buf, 'PNG', compress_level=2)
    data = buf.getvalue()
    digest = sha256(data).hexdigest()
    directory = root() / 'template_assets'
    directory.mkdir(exist_ok=True)
    target = directory / (digest + '.png')
    with NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(data)
    try:
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return digest


def _slot(item):
    from .renderer import Slot
    x, y, angle, gap, top, bottom, width, gaze = item['slot']
    s = 1024/1254
    return Slot(x*s, y*s, angle, gap*s, top*s, bottom*s, width*s, gaze)


def _original(item):
    raw = (DIRECTORY / 'assets' / (item['id'] + '.png')).read_bytes()
    if sha256(raw).hexdigest() != item['sha256']:
        raise ValueError('Unexpected chase artwork digest')
    with Image.open(BytesIO(raw)) as src:
        if src.size != (1254, 1254):
            raise ValueError('Unexpected chase artwork size')
        scene = src.convert('RGB')
        scene.thumbnail((1024, 1024))
        return scene


def _install(key, item):
    import numpy as np
    from ..catalog import publish
    from .renderer import repair

    slot = _slot(item)
    scene = _original(item)
    clean = repair(np.asarray(scene), slot, np.asarray(item['erase']) * (1024/1254))
    roi, _, _ = slot.grid(clean.shape)
    y, x = roi
    spec = dict(width=1024, height=1024, reference_asset=_png(scene),
                background_prepared=True, layers=[
        dict(type='asset', value=_png(Image.fromarray(clean)), box=[0, 0, 1024, 1024]),
        dict(type='face', slot=0, tone='original', value=key,
             box=[x.start, y.start, x.stop-x.start, y.stop-y.start]),
    ])
    metadata = dict(
        name=item['title'], tags=[item['holiday'], '大头', '换脸', *item['tags']],
        keywords=[item['title'], item['holiday'], '节日大逃跑', '心虚', '惊慌', *item['tags']],
        min_images=1, max_images=1, min_texts=0, max_texts=0, default_texts=[],
        input_hint='上传一张清晰的单人正脸照，自动匹配追逐表情',
        origin='gensticker-chase-v3', author='GenSticker', license='AI 生成节日底图',
        source_url='https://github.com/MIKL2077/GenSticker', animated=False,
        subject_types=['person'], slot_aspect=1.0, compositing_method='chase-v3',
    )
    publish(key, metadata, spec, minimum_version=3)


def restore():
    """Install new keys only. Never bring a withdrawn or blocked template back."""
    with closing(connect()) as db:
        known = {r[0] for r in db.execute(
            'SELECT key FROM templates UNION SELECT key FROM template_blocks')}
    pending = [key for key in SCENES if key not in known]
    for key in pending:
        _install(key, SCENES[key])
    return len(pending)


def composite(canvas, source, layer, inputs):
    import numpy as np
    from ..face_slot import FaceInputError
    from .renderer import Acting, act, fit, locate, reflections

    item = SCENES[layer.value]
    slot = _slot(item)
    if canvas.size != (1024, 1024):
        raise FaceInputError('追逐模板尺寸不匹配')
    cache_key = ('chase-v3', layer.slot)
    try:
        if cache_key not in inputs:
            inputs[cache_key] = locate(source)
        face = inputs[cache_key]
        texture = act(face, Acting(*item['cue']))
        if face.dark:
            texture = reflections(face, texture, np.asarray(_original(item)), slot, item['erase'])
        result = fit(np.asarray(canvas.convert('RGB')), slot, face, texture)
    except ValueError as error:
        raise FaceInputError(str(error)) from error
    except (RuntimeError, ImportError) as error:
        raise FaceInputError('人脸定位服务暂不可用，请稍后再试') from error
    x, y, w, h = layer.box
    canvas.paste(Image.fromarray(result[y:y+h, x:x+w]), (x, y))
