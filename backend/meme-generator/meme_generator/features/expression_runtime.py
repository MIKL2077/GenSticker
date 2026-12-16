"""Request-local A/B adapter for authored slots and native meme functions."""
import hashlib
import logging
import os
from collections import OrderedDict
from pathlib import Path
import threading
from functools import lru_cache, wraps
from contextlib import contextmanager
from contextvars import ContextVar

import cv2
import numpy as np
from PIL import Image, ImageOps

from . import expression_math as math, template_pack
from .store import root

SEGMENT_SHA256 = 'c6748b1253a99067ef71f7e26ca71096cd449baefa8f101900ea23016507e0e0'
SEGMENT_URL = 'https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_multiclass_256x256/float32/latest/selfie_multiclass_256x256.tflite'
_detector = _segmenter = None
_lock = threading.RLock()
_log = logging.getLogger(__name__)
_shared_inputs = ContextVar('expression_inputs', default=None)
_placed_layers = ContextVar('placed_expression_layers', default=None)


@contextmanager
def placed_layers():
    """Track successful placements for just one timeline, even inside a parallel job."""
    layers = []
    token = _placed_layers.set(layers)
    try:
        yield layers
    finally:
        _placed_layers.reset(token)


@contextmanager
def shared_inputs(cache):
    token=_shared_inputs.set(cache)
    try:yield
    finally:_shared_inputs.reset(token)


def warmup():
    global _detector, _segmenter
    with _lock:
        if _detector is not None and _segmenter is not None:
            return True
        from .face_fusion import MODEL_SHA256
        face = Path(os.getenv('GENSTICKER_FACE_LANDMARK_MODEL', str(root()/'models/face_landmarker-v1.task')))
        segment = Path(os.getenv('GENSTICKER_EXPRESSION_SEGMENT_MODEL', str(root()/'models/selfie_multiclass_256x256.tflite')))
        for path, digest, bound in [(face, MODEL_SHA256, 5_000_000), (segment, SEGMENT_SHA256, 20_000_000)]:
            if not path.is_file():
                return False
            if path.stat().st_size > bound or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('expression model checksum mismatch')
        if extra := os.getenv('GENSTICKER_FUSION_SITE'):
            import site
            site.addsitedir(extra)
        from mediapipe.tasks import python
        from mediapipe.tasks.python import vision
        detector = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
            base_options=python.BaseOptions(model_asset_path=str(face), delegate=python.BaseOptions.Delegate.CPU),
            num_faces=1, output_face_blendshapes=False, min_face_detection_confidence=.4, min_face_presence_confidence=.4))
        try:
            segmenter = vision.ImageSegmenter.create_from_options(vision.ImageSegmenterOptions(
                base_options=python.BaseOptions(model_asset_path=str(segment), delegate=python.BaseOptions.Delegate.CPU),
                output_confidence_masks=True, output_category_mask=False))
        except Exception:
            detector.close()
            raise
        _detector, _segmenter = detector, segmenter
        return True


def close():
    global _detector, _segmenter
    with _lock:
        for model in [_detector, _segmenter]:
            if model is not None:
                model.close()
        _detector = _segmenter = None
    _assets.clear()
    reference_frames.cache_clear()
    from .expression_driver import close as close_driver
    close_driver()


def cutout_matte(alpha, points):
    """Use a supplied silhouette only when the core of a frontal face is intact."""
    if cv2.countNonZero(cv2.compare(alpha, 16, cv2.CMP_LT)) < alpha.size * .02:
        return None
    eyes = np.array([points[math.L_EYE].mean(0), points[math.R_EYE].mean(0)])
    span = float(np.linalg.norm(eyes[1] - eyes[0]))
    if span < 48 or abs(eyes[1, 1] - eyes[0, 1]) > span * .35:
        return None
    axis = (eyes[1] - eyes[0]) / span
    if abs((points[1] - eyes.mean(0)) @ axis) > span * .26:
        return None
    features = points[math.L_BROW + math.R_BROW + math.L_EYE + math.R_EYE + math.NOSE + math.OUTER]
    if np.any(features < 1) or np.any(features >= np.array(alpha.shape[::-1]) - 1):
        return None
    core = math.poly(alpha.shape, cv2.convexHull(features))
    if cv2.minMaxLoc(alpha, mask=core)[0] < 224:
        return None
    face = math.poly(alpha.shape, points[math.OVAL]).astype(np.float32) / 255
    return cv2.GaussianBlur(face * (alpha.astype(np.float32) / 255), (0, 0), .6)


def prepare(source, *, animal_driver=False):
    """Detect once. Only animal drivers can use a pre-existing cutout directly."""
    image = ImageOps.exif_transpose(source).convert('RGBA')
    if image.width*image.height > 4_000_000 or image.getchannel('A').getbbox() is None:
        from .face_slot import FaceInputError
        raise FaceInputError('图片过大或为空，请先裁剪或更换图片')
    image.thumbnail((640,640))
    try:
        with _lock:
            if not warmup():
                return None
            import mediapipe as mp
            rgb = np.array(image.convert('RGB'))
            data = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            result = _detector.detect(data)
            if not result.face_landmarks:
                return None
            p = np.array([[p.x*image.width,p.y*image.height] for p in result.face_landmarks[0]],np.float32)
            if animal_driver:
                matte = cutout_matte(np.asarray(image.getchannel('A')), p)
                if matte is not None:
                    return {'rgb': rgb, 'p': p, 'matte': matte, 'cutout': True}
            seg = _segmenter.segment(data)
            hair, skin, accessories = (seg.confidence_masks[index].numpy_view().squeeze().copy()
                                       for index in (1, 3, 5))
    except (ImportError, OSError, RuntimeError) as exc:
        _log.warning('A/B source preparation unavailable (%s); retaining original slot', type(exc).__name__)
        return None
    face = math.poly((image.height,image.width),p[math.OVAL]).astype('float32')/255
    alpha = np.array(image.getchannel('A'),dtype='float32')/255
    matte = cv2.GaussianBlur(face*np.clip((hair+skin+accessories)*1.6,0,1)*alpha,(0,0),.6)
    eye_region = math.poly(face.shape,p[[33,70,300,263,425,205]])>0
    accessory = float(np.mean(accessories[eye_region])) if eye_region.any() else 0
    return {'supported':True,'image':image,'rgb':rgb,'p':p,'n':math.normalized(p),
            'matte':matte,'hair':hair*alpha,'glasses':accessory>.12}


class TemplateAssets:
    """Keep decoded template PNGs for a timeline, never photos or generated pixels."""

    def __init__(self, limit):
        self.limit = limit
        self.entries = OrderedDict()
        self.used = 0
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.used = 0

    def remember(self, key, decode):
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]
        pixels = decode()
        if pixels is None or pixels.nbytes > self.limit:
            return pixels
        with self.lock:
            if key not in self.entries:
                while self.used + pixels.nbytes > self.limit or len(self.entries) >= 160:
                    self.used -= self.entries.popitem(last=False)[1].nbytes
                self.entries[key] = pixels
                self.used += pixels.nbytes
            return self.entries[key]

    def load(self, directory, digest, mode):
        from meme_generator.safe_images import open_image

        def decode():
            packed = template_pack.png(directory, digest, mode)
            if packed is not None:
                return packed
            with open_image(Path(directory) / (digest + '.png')) as image:
                return np.asarray(image.convert(mode))
        return self.remember((directory, digest, mode), decode)


_assets = TemplateAssets(24 * 1024 * 1024)


def _asset(directory, digest, mode):
    return _assets.load(directory, digest, mode)


@lru_cache(maxsize=2)
def reference_frames(directory, digest):
    """Read-only template frames shared by the clean plate and expression guide."""
    from meme_generator.safe_images import open_image
    packed = template_pack.timeline(directory, digest)
    if packed is not None:
        return packed
    frames = []
    with open_image(Path(directory) / (digest + '.gif'), max_frames=40,
                    max_total_pixels=8_000_000, collect_rgba=frames):
        return tuple(frames)


def guide(recipe, *, canvas_size=None):
    directory = str(root()/'template_assets')
    patch = _asset(directory, recipe.base_asset, 'RGB')
    mask = _asset(directory, recipe.mask_asset, 'L')
    if recipe.reference_format == 'gif':
        frame = reference_frames(directory, recipe.reference_asset)[recipe.reference_index]
        if (canvas_size and recipe.driver and recipe.domain == 'animal' and recipe.base_box
                and recipe.driver.method != 'geometry-eye-v4'):
            if frame.size != canvas_size or mask.shape != canvas_size[::-1]:
                raise ValueError('expression guide size mismatch')
            x, y, w, h = recipe.base_box
            if patch.shape[:2] != (h, w):
                raise ValueError('expression clean patch size mismatch')
            left, top, width, height = cv2.boundingRect(mask)
            if (0 <= x <= left and left + width <= x + w <= frame.width and
                    0 <= y <= top and top + height <= y + h <= frame.height):
                # A clean patch covering the entire edit needs no full canvas copy.
                return {'original': np.asarray(frame.crop((x, y, x+w, y+h)).convert('RGB')),
                        'base': patch, 'mask': mask[y:y+h, x:x+w], 'offset': (x, y),
                        'p': np.array(recipe.points, np.float32)}
        original = np.asarray(frame.convert('RGB'))
    else:
        original = _asset(directory, recipe.reference_asset, 'RGB')
    if recipe.base_box:
        x,y,w,h=recipe.base_box
        if patch.shape[:2]!=(h,w):raise ValueError('expression clean patch size mismatch')
        base=original.copy();base[y:y+h,x:x+w]=patch
    else:base=patch
    authored={'original':original,'base':base,'mask':mask,'p':np.array(recipe.points,np.float32)}
    if recipe.controls:
        authored['components']=[(c,_asset(directory,c.mask_asset,'L')) for c in recipe.controls.components]
        if any(mask.shape!=original.shape[:2] for _,mask in authored['components']):raise ValueError('component guide size mismatch')
    return authored


def prepared_portrait(source, slot, cache, *, animal_driver=False):
    """Share both successful detection and no-face results within one job."""
    key = ('animal-portrait' if animal_driver else 'expression', slot)
    if key not in cache:
        with _lock:
            if key not in cache:
                cache[key] = prepare(source, animal_driver=True) if animal_driver else prepare(source)
    return cache[key]


def _covered_patch(directory, size, layer, recipe):
    """Cache only the template crop when every visible layer pixel will be replaced."""
    from meme_generator.safe_images import open_image

    def decode():
        packed = template_pack.patch(directory, size, layer, recipe)
        if packed is not None:
            return packed
        x, y, w, h = layer.box
        with open_image(Path(directory) / (layer.value + '.png')) as overlay:
            if overlay.size != (w, h):
                return None
            alpha = np.asarray(overlay.convert('RGBA').getchannel('A'))
        mask = template_pack.png(directory, recipe.mask_asset, 'L')
        if mask is None:
            with open_image(Path(directory) / (recipe.mask_asset + '.png')) as source:
                mask = np.asarray(source.convert('L'))
        if mask.shape != size[::-1]:
            return None
        crop = mask[y:y+h, x:x+w]
        if cv2.countNonZero(mask) != cv2.countNonZero(crop) or np.any((alpha > 0) & (crop == 0)):
            return None
        # Keep RGB even under holes in the mask. The lighting estimate samples
        # the entire bounding box, including adjacent pixels of the clean plate.
        base = template_pack.png(directory, recipe.base_asset, 'RGB')
        if base is None:
            with open_image(Path(directory) / (recipe.base_asset + '.png')) as source:
                if source.size != size:
                    return None
                plate = np.asarray(source.crop((x, y, x+w, y+h)).convert('RGB'))
        elif base.shape[:2] == size[::-1]:
            plate = base[y:y+h, x:x+w]
        else:
            return None
        from .driver_detail import clean_chin
        if template_pack.jaw_plate(recipe):
            plate = clean_chin(plate, crop)
        pixels = np.dstack((plate, crop))
        pixels.flags.writeable = False
        return pixels

    key = (directory, size, layer.value, layer.box, recipe.mask_asset, recipe.base_asset,
           template_pack.jaw_plate(recipe))
    return _assets.remember(key, decode)


def _prepare_pair(base, frame, images, cache, overlay, face, reference):
    """A covered layer may be omitted only if this face will replace all its pixels."""
    recipe = face.expression
    if (overlay.type != 'asset' or face.type != 'face' or face.slot >= len(images)
            or not recipe or not recipe.driver or recipe.domain != 'animal' or recipe.base_box
            or recipe.reference_format != 'gif'
            or recipe.reference_asset != frame.asset or recipe.reference_index != frame.source_index):
        return None
    # The general multi-layer renderer never retouches the chin.
    if len(frame.layers) > 2 and template_pack.jaw_plate(recipe):
        return None
    needs_reference = recipe.driver.method == 'geometry-eye-v4'
    if needs_reference and (reference is None or reference.size != base.size):
        return None
    portrait = prepared_portrait(images[face.slot], face.slot, cache, animal_driver=True)
    if portrait is None:
        return None
    pixels = _covered_patch(str(root() / 'template_assets'), base.size, overlay, recipe)
    if pixels is None:
        return None
    # A three-channel slice of RGBA still has a four-byte pixel stride.
    # Split once here so the lighting, mask and blend operations can all
    # consume contiguous input without a separate conversion at each call.
    patch = cv2.cvtColor(pixels, cv2.COLOR_RGBA2RGB)
    mask = cv2.extractChannel(pixels, 3)
    authored = dict(original=patch, base=patch, mask=mask, offset=overlay.box[:2],
                    p=np.asarray(recipe.points, np.float32), domain=recipe.domain)
    if needs_reference:
        authored['reference_rgb'] = np.asarray(reference.convert('RGB'))
    return portrait, authored, recipe, face.slot


def render_pair(base, frame, images, cache, *, reference=None):
    """Preflight both pairs before placement. Fall back as a whole, in layer order."""
    from .expression_driver import render_frame

    layers = frame.layers
    if len(layers) not in (2, 4):
        return None
    pairs = []
    for i in range(0, len(layers), 2):
        pair = _prepare_pair(base, frame, images, cache, layers[i], layers[i+1], reference)
        if pair is None:
            return None
        pairs.append(pair)
    results = []
    for portrait, authored, recipe, slot in pairs:
        driven = render_frame(portrait, authored, recipe.driver, cache, slot)
        if driven is None:
            return None
        results.append((authored, recipe, driven))
    canvas = base.convert('RGB')
    for authored, recipe, driven in results:
        _place(canvas, authored, recipe, cache, *driven)
    return canvas


def _place(canvas, authored, recipe, cache, result, metrics):
    # Keep CURRENT canvas outside support: text/other subjects may already be edited.
    allowed = cv2.threshold(authored['mask'], 0, 255, cv2.THRESH_BINARY)[1]
    canvas.paste(result, authored.get('offset', (0, 0)), Image.fromarray(allowed))
    layers = _placed_layers.get()
    if layers is not None:
        layers.append(recipe)
    cache.setdefault('expression_stats', []).append({'mode': recipe.mode, 'applied': True, **metrics})


def composite(canvas, source, recipe, slot, cache):
    animal_driver = recipe.driver is not None and recipe.domain == 'animal'
    portrait = prepared_portrait(source, slot, cache, animal_driver=animal_driver)
    stats = cache.setdefault('expression_stats',[])
    if portrait is None:
        stats.append({'mode':recipe.mode,'applied':False,'reason':'source_face_unavailable'})
        return False
    authored = guide(recipe, canvas_size=canvas.size)
    expected = authored['mask'].shape if 'offset' in authored else (canvas.height, canvas.width)
    if authored['base'].shape[:2] != expected or authored['mask'].shape != expected:
        raise ValueError('expression guide size mismatch')
    if recipe.driver:
        from .expression_driver import render_frame
        authored['domain'] = recipe.domain
        driven = render_frame(portrait, authored, recipe.driver, cache, slot)
        if driven is None:
            stats.append({'mode': recipe.mode, 'applied': False, 'reason': 'expression_driver_unavailable'})
            return False
        result, metrics = driven
    elif recipe.controls:
        from .expression_controls import render_frame
        result,metrics=render_frame(portrait,authored,.58 if recipe.mode=='A' else .94,recipe.domain,recipe.controls)
    else:
        result, metrics = math.render_frame(portrait,authored,.58 if recipe.mode=='A' else .94,recipe.domain)
    _place(canvas, authored, recipe, cache, result, metrics)
    return True


def native_input(source, recipe, cache, slot):
    """Retarget in the uploaded photo's coordinates before native layout/props run.

    Native scripts retain their own transforms, text, layers, timing and encoders.
    A native template without a measured expression recipe preserves its input.
    """
    if recipe.driver:
        # Reviewed drivers have a declarative-canvas contract only.
        return source
    portrait = prepared_portrait(source, slot, cache)
    if portrait is None:
        cache.setdefault('expression_stats',[]).append({'mode':recipe.mode,'applied':False,'reason':'source_face_unavailable'})
        return source
    authored = guide(recipe)
    target = math.unnormalized(math.normalized(authored['p']),portrait['p']).astype('float32')
    h,w = portrait['rgb'].shape[:2]
    donor, donor_alpha, _ = math.warp(authored['original'],np.ones(authored['mask'].shape,np.float32),
        authored['p'][math.IDS],target[math.IDS],(h,w))
    original = portrait['rgb'].copy()
    original[donor_alpha>.5] = donor[donor_alpha>.5]
    mask = math.poly((h,w),portrait['p'][math.OVAL])
    mask[np.array(portrait['image'].getchannel('A'))==0] = 0
    local = {'original':original,'base':portrait['rgb'],'mask':mask,'p':target}
    if recipe.controls:
        from .expression_controls import render_frame
        local['components']=[]
        for component,component_mask in authored.get('components',[]):
            _,alpha,_=math.warp(authored['original'],component_mask.astype('float32')/255,authored['p'][math.IDS],target[math.IDS],(h,w))
            local['components'].append((component,(np.clip(alpha,0,1)*255).astype('uint8')))
        out,metrics=render_frame(portrait,local,.58 if recipe.mode=='A' else .94,recipe.domain,recipe.controls)
    else:
        out, metrics = math.render_frame(portrait,local,.58 if recipe.mode=='A' else .94,recipe.domain)
    pixels = np.array(portrait['image']);allowed = mask>0
    pixels[allowed,:3] = np.array(out)[allowed]
    cache.setdefault('expression_stats',[]).append({'mode':recipe.mode,'applied':True,**metrics})
    return Image.fromarray(pixels)


def wrap_native(function, policy):
    from .declarative import ExpressionRecipe
    recipe = ExpressionRecipe.model_validate(policy['recipe']) if policy.get('recipe') else None
    @wraps(function)
    def generate(images,texts,args):
        if recipe is None:
            return function(images,texts,args)
        from pil_utils import BuildImage
        shared=_shared_inputs.get()
        cache = {} if shared is None else shared
        adjusted = [BuildImage(native_input(image.image,recipe,cache,i)) for i,image in enumerate(images)]
        return function(adjusted,texts,args)
    return generate
