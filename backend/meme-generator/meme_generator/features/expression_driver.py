"""Frozen v1 drivers plus opt-in, per-template v2/v3 review candidates.

GANimation performs 128px ONNX CPU inference with a pinned local model. A single
process-wide lock serializes inference; portrait/crop/state caches belong to the
request or nine-result job, never a global cache. No downloading or photo files.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import logging
import math
import os
from pathlib import Path
import threading

import cv2
import numpy as np
from PIL import Image

from . import driver_detail, driver_lips, driver_mesh, driver_timing, expression_math as m
from .store import root

try:
    from . import _pixels
except ImportError:
    _pixels = None

MODEL_FILENAME = 'ganimation-emotionnet-v1.onnx'
MODEL_SHA256 = 'e4ceefd1c354a1e13a1d46e322108aeb5024d846ee7536468d19aca3f51b6f46'
MODEL_MAX_BYTES = 36_000_000
AU_ORDER = (1, 2, 4, 5, 6, 7, 9, 10, 12, 14, 15, 17, 20, 23, 25, 26, 45)
_lock = threading.RLock()
_session = None
_log = logging.getLogger(__name__)
_plans = ContextVar('expression_plans', default=None)
LEARNED = {'ganimation-emotionnet-v1', 'ganimation-mouth-eye-v3'}


def interpolation_plan(states):
    """Reuse nearby predictions only when the AU curve is locally linear."""
    unique = sorted(set(states))
    if len(unique) < 3:
        return {}
    axis = int(np.ptp(unique, axis=0).argmax())
    unique.sort(key=lambda state: state[axis])
    vectors = np.asarray(unique)
    plan = {}
    start = 0
    while start < len(unique) - 2:
        for end in range(len(unique) - 1, start + 1, -1):
            delta = vectors[end] - vectors[start]
            if np.abs(delta).max() > .201:
                continue
            offsets = vectors[start + 1:end] - vectors[start]
            weights = offsets @ delta / (delta @ delta)
            if np.any((weights <= 0) | (weights >= 1)):
                continue
            if np.abs(offsets - weights[:, None] * delta).max() > .036:
                continue
            for state, weight in zip(unique[start + 1:end], weights):
                plan[state] = (unique[start], unique[end], float(weight))
            start = end
            break
        else:
            start += 1
    return plan


def isolated_peak(states):
    """Only co-varying lip part and jaw drop may share a local mouth edit."""
    # A jaw plateau may still contain several degrees of lip separation.
    peak = max(states, key=lambda state: (jaw_action(state), sum(state[14:16])))
    if jaw_action(peak) < .4 or len(set(states)) < 2:
        return None
    for state in states:
        if state[:14] != peak[:14] or state[16] != peak[16]:
            return None
        if abs(state[14] - state[15]) > .151 or any(state[i] > peak[i] for i in (14, 15)):
            return None
    return peak


@contextmanager
def animation_states(frames):
    curves = {}
    for frame in frames:
        for layer in frame.layers:
            recipe = layer.expression
            if recipe and recipe.domain == 'animal' and recipe.driver:
                key = (layer.slot, recipe.driver.method)
                curves.setdefault(key, []).append(recipe)
    plans = {}
    timing = {}
    for key, recipes in curves.items():
        timing.update(driver_timing.calibrate(recipes))
        if key[1] not in LEARNED:
            continue
        states = [timing[id(r.driver)].aus if id(r.driver) in timing else r.driver.aus for r in recipes]
        primary = isolated_peak(states)
        peak = primary
        if peak is None:
            # Keep the previous alternate-crop recovery for less regular curves.
            candidate = max(states, key=jaw_action)
            if jaw_action(candidate) >= .4 and all(
                    state[:14] == candidate[:14] and state[16] == candidate[16] for state in states):
                peak = candidate
        smile = driver_detail.smile_peak(states) if key[1] == 'ganimation-emotionnet-v1' else None
        plans[key] = (interpolation_plan(states), peak, primary is not None, smile)
    token = _plans.set((plans, timing))
    try:
        yield
    finally:
        _plans.reset(token)


def warmup():
    global _session
    with _lock:
        if _session is not None:
            return True
        path = Path(os.getenv('GENSTICKER_EXPRESSION_DRIVER_MODEL', str(root() / 'models' / MODEL_FILENAME)))
        if not path.is_file():
            return False
        if path.stat().st_size > MODEL_MAX_BYTES or hashlib.sha256(path.read_bytes()).hexdigest() != MODEL_SHA256:
            raise ValueError('expression driver model checksum mismatch')
        if extra := os.getenv('GENSTICKER_EXPRESSION_DRIVER_SITE'):
            import site
            site.addsitedir(extra)
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        _session = ort.InferenceSession(str(path), options, providers=['CPUExecutionProvider'])
        return True


def close():
    global _session
    with _lock:
        _session = None


def align(source):
    points = source['p']
    anchors = np.array([points[m.L_EYE].mean(0), points[m.R_EYE].mean(0), points[m.OUTER].mean(0)], np.float32)
    matrix = cv2.getAffineTransform(anchors, np.array([[42, 46], [86, 46], [64, 85]], np.float32))
    rgb = cv2.warpAffine(source['rgb'], matrix, (128, 128), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
    points = points @ matrix[:, :2].T + matrix[:, 2]
    matte = cv2.warpAffine(source['matte'], matrix, (128, 128), flags=cv2.INTER_LINEAR)
    return {'rgb': rgb, 'p': points.astype('float32'), 'matte': matte, 'alignment': matrix,
            'animal_matte': feature_matte(points, matte)}


def feature_matte(points, matte):
    """Anchor the transition to facial features instead of cutting out the jaw."""
    core = np.zeros(matte.shape, np.uint8)
    features = m.L_BROW + m.R_BROW + m.L_EYE + m.R_EYE + m.NOSE + m.OUTER
    hull = cv2.convexHull(np.rint(points[features]).astype(np.int32))
    cv2.fillConvexPoly(core, hull, 1)
    distance = cv2.distanceTransform(1 - core, cv2.DIST_L2, 3)
    weight = np.clip((distance - 3) / 17, 0, 1)
    return matte * (1 - weight * weight * (3 - 2 * weight))


def preserve_identity(edited, portrait, values):
    """Keep unanimated features and bound color drift without closing the mouth."""
    source = portrait['rgb']
    if 'identity_masks' not in portrait:
        points = portrait['p']
        nose = m.poly(source.shape[:2], cv2.convexHull(points[m.NOSE]))
        nose = cv2.dilate(nose, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
        nose = cv2.GaussianBlur(nose.astype(np.float32) / 255, (0, 0), 2.0)
        portrait['identity_masks'] = nose[..., None]
    nose_weight = portrait['identity_masks'] * (.85 - .65 * max(values[6], values[7]))
    result = edited.astype(np.float32) * (1 - nose_weight) + source * nose_weight
    red_cast = result[..., 0] - result[..., 1]
    original_cast = source[..., 0].astype(np.float32) - source[..., 1]
    excess = np.clip(red_cast - np.maximum(original_cast, 30) - 16, 0, 70)
    result[..., 0] -= excess * .55
    result[..., 1:] += excess[..., None] * .15
    return np.clip(result, 0, 255).astype(np.uint8)


def geometric(points, values):
    aus = dict(zip(AU_ORDER, values))
    desired = points.copy()
    for eye in [m.L_EYE, m.R_EYE]:
        center = points[eye].mean(0)
        aperture = np.clip(1 - aus[45] * .90 + aus[5] * .22 - aus[7] * .15, .10, 1.2)
        desired[eye, 1] = center[1] + (points[eye, 1] - center[1]) * aperture
    for brow in [m.L_BROW, m.R_BROW]:
        desired[brow, 1] -= (aus[1] + aus[2]) * 1.6
        desired[brow, 1] += aus[4] * 1.2
    center = points[m.OUTER].mean(0)
    for group in [m.OUTER, m.INNER]:
        desired[group, 1] = center[1] + (points[group, 1] - center[1]) * (1 + .7 * aus[26] + .35 * aus[25])
    desired[[61, 291], 1] -= aus[12] * 2
    desired[[61, 291], 1] += aus[15] * 1.5
    return desired


def deform(rgb, points, desired, *, portrait=None):
    anchors = np.array([[0, 0], [64, 0], [127, 0], [0, 64], [127, 64], [0, 127], [64, 127], [127, 127]], np.float32)
    landmarks = points[m.IDS]
    visible = np.all((landmarks >= 0) & (landmarks <= 127), axis=1)
    before = np.vstack([landmarks[visible], anchors]).astype('float32')
    after = np.vstack([desired[m.IDS][visible], anchors]).astype('float32')
    return driver_mesh.warp(rgb, before, after, portrait=portrait)


def bounded_deform(rgb, points, desired, *, portrait=None):
    for attempt in range(6):
        try:
            return deform(rgb, points, desired, portrait=portrait)
        except driver_mesh.FoldedMeshError:
            if attempt == 5:
                raise
            desired = (points + desired) * .5


def eye_geometry(rgb, points, values, gaze_x=0, *, inner_brow=False, portrait=None):
    """Opt-in v2: monotone eyelid remap of the person's own texture.

    Each vertical scanline maps a narrow eyelid band into a bounded aperture,
    then joins the unchanged surrounding face. No template feature pixels or
    generated eye/teeth texture. Gaze is a small interior texture displacement,
    not a reconstructed eyeball or a guarantee for obscured eyes/glasses.
    """
    aus=dict(zip(AU_ORDER,values))
    # Preserve the frozen v1 math. Stronger inner-brow slant is v2-only.
    desired=geometric(points,values)
    for group in [m.L_EYE,m.R_EYE]:desired[group]=points[group]
    for brow in [m.L_BROW,m.R_BROW]:
        center=points[brow].mean(0)
        inner=1-np.clip(np.abs(points[brow,0]-64)/28,0,1)
        if inner_brow:
            # Opt-in v4: AU1 raises the inner brow independently of AU2.
            # V2 retains its original uniform brow lift and exact output.
            desired[brow,1]=points[brow,1]-aus[1]*5*inner-aus[2]*3*(1-inner)
        desired[brow,1]+=aus[4]*(inner*3.5-1.0)
        desired[brow,0]+=(64-center[0])*aus[4]*.025
    # Blink and gaze often vary while the rest of the mesh is unchanged.
    # Only reuse a deformation belonging to this aligned, request-local portrait.
    if portrait is not None and (portrait.get('rgb') is not rgb or portrait.get('p') is not points):
        raise ValueError('mismatched expression portrait')
    prior = portrait.get('lid_base') if portrait is not None else None
    if prior is not None and np.array_equal(prior[0], desired):
        base = prior[1]
    else:
        base = bounded_deform(rgb, points, desired, portrait=portrait) if np.any(desired != points) else rgb
        if portrait is not None:
            portrait['lid_base'] = (desired, base)
    out = base.copy()
    height,width=out.shape[:2]
    for group in [m.L_EYE,m.R_EYE]:
        eye=points[group];cx,cy=eye.mean(0)
        half_width=max(3,float(np.ptp(eye[:,0]))*.6)
        radius=max(1.8,float(np.ptp(eye[:,1]))*.65)
        outside=max(radius*3.2,8)
        reach = max(radius * 2, 4)
        left, right = max(0, math.floor(cx-half_width)), min(width, math.ceil(cx+half_width)+1)
        top, bottom = max(0, math.floor(cy-reach)), min(height, math.ceil(cy+reach)+1)
        if left >= right or top >= bottom:
            continue
        region = np.s_[top:bottom, left:right]
        yy, xx = np.mgrid[top:bottom, left:right].astype(np.float32)
        taper=np.maximum(0,1-((xx-cx)/half_width)**2)**2
        aperture=np.clip(1-aus[45]*.97+aus[5]*.8-aus[7]*.45,.035,1.8)
        scale=1+(aperture-1)*taper
        band=radius*scale;dy=yy-cy;distance=np.abs(dy)
        mapped=np.where(distance<band,distance/scale,
            radius+(distance-band)*(outside-radius)/np.maximum(outside-band,.1))
        map_y=np.where(distance<outside,cy+np.sign(dy)*mapped,yy).astype('float32')
        before_eye=out[region]
        edited=cv2.remap(out,xx,map_y,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT_101)
        # Restrict the warp to the eyelid socket. Dark frame/eyelash pixels
        # outside the original eyelid are protected, rather than stretching
        # an entire pair of glasses with the eye aperture.
        eye_polygon=m.poly((height,width),eye)
        protected=cv2.dilate(eye_polygon,np.ones((3,3),np.uint8))[region]==0
        protected&=cv2.cvtColor(before_eye,cv2.COLOR_RGB2GRAY)<125
        blend=np.clip(1-((xx-cx)/half_width)**2-((yy-cy)/max(radius*2,4))**2,0,1)
        blend=np.minimum(1,blend*3);blend[protected]=0
        out[region]=np.clip(edited*blend[...,None]+before_eye*(1-blend[...,None]),0,255).astype('uint8')
        if gaze_x:
            inside=eye_polygon.astype('float32')/255
            inside=cv2.GaussianBlur(inside,(0,0),.65)
            shift=gaze_x*float(np.ptp(eye[:,0]))
            gy, gx = np.mgrid[:height, :width].astype(np.float32)
            out=cv2.remap(out,gx-shift*inside,gy,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REFLECT_101)
    return out


def masked_median(rgb, mask, count):
    ranks = [(count - 1) // 2, count // 2]
    channels = []
    for channel in range(3):
        histogram = cv2.calcHist([rgb], [channel], mask, [256], [0, 256])
        channels.append(histogram.cumsum().searchsorted(ranks, side='right').mean())
    return np.asarray(channels)


def upper_detail(source, portrait, edited):
    """Sample the original at twice the alignment resolution, protecting animated eyelids."""
    matrix = portrait.get('alignment')
    if matrix is None or np.linalg.norm(matrix[:, :2], axis=1).max() > .8:
        return None
    # The high-resolution source is fixed even as the eyelid mask changes.
    if 'upper_source' not in portrait:
        transform = matrix * 2
        transform[:, 2] += .5
        portrait['upper_source'] = cv2.warpAffine(
            source['rgb'], transform, (256, 144), flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REFLECT_101)
    detail = portrait['upper_source']
    changes = cv2.absdiff(edited[:72], portrait['rgb'][:72]).max(axis=2)
    weight = np.clip(1 - cv2.dilate(changes, np.ones((3, 3), np.uint8)).astype(np.float32) / 35, 0, 1)
    weight[-8:] *= np.linspace(1, 0, 8)[:, None]
    weight = cv2.resize(cv2.GaussianBlur(weight, (5, 5), 1), (256, 144))[..., None]
    base = cv2.resize(edited[:72], (256, 144), interpolation=cv2.INTER_CUBIC)
    return np.rint(detail * weight + base * (1 - weight)).astype(np.uint8)


def blend_region(foreground, background, alpha, shift):
    """Keep the original float32 color shift and the matte's own precision."""
    if shift is not None:
        foreground = cv2.add(foreground, tuple(float(v) for v in shift.astype(np.float32)),
                             dtype=cv2.CV_32F)
        np.clip(foreground, 0, 255, out=foreground)
    difference = cv2.subtract(foreground, background, dtype=cv2.CV_32F)
    depth = cv2.CV_64F if alpha.dtype == np.float64 else cv2.CV_32F
    weights = cv2.merge([alpha, alpha, alpha])
    cv2.multiply(difference, weights, dst=weights, dtype=depth)
    cv2.add(weights, background, dst=weights, dtype=depth)
    return np.clip(weights, 0, 255, out=weights).astype(np.uint8)


def blend_lit(foreground, background, alpha, light):
    """Avoid full-size intermediate arrays on the common RGB8/float64 path."""
    if (_pixels is not None and alpha.dtype == np.float64 and light.dtype == np.float32
            and foreground.dtype == background.dtype == np.uint8
            and foreground.shape == background.shape == light.shape == (*alpha.shape, 3)
            and 0 < alpha.size <= 1024 * 1024):
        raw = _pixels.blend(np.ascontiguousarray(foreground), np.ascontiguousarray(background),
                            np.ascontiguousarray(light), np.ascontiguousarray(alpha))
        return np.frombuffer(raw, np.uint8).reshape(foreground.shape)
    return blend_region(driver_detail.apply_light(foreground, light), background, alpha, None)


def detailed_portrait(portrait, edited, detail):
    """Keep only the last enlarged state within the current aligned portrait."""
    if detail is None:
        return portrait
    previous = portrait.get('last_enlargement')
    if previous is None or previous[0] is not edited or previous[1] is not detail:
        enlarged = cv2.resize(edited, (256, 256), interpolation=cv2.INTER_CUBIC)
        enlarged[:144] = detail
        portrait['last_enlargement'] = edited, detail, enlarged
    return dict(portrait, enlarged=portrait['last_enlargement'][2])


def feather_alpha(matte, mask, scale, animal):
    """Feather a private warped matte without changing either input mask."""
    allowed = mask.astype(np.float32) / 255
    # Keep one zero pixel on each side even when support fills the box.
    support = np.zeros((mask.shape[0]+2, mask.shape[1]+2), np.uint8)
    np.logical_and(matte > .2, mask > 127, out=support[1:-1, 1:-1])
    edge = cv2.distanceTransform(support, cv2.DIST_L2, 3)[1:-1, 1:-1]
    # Keep division precision determined by the scale, including float64.
    alpha = edge / max(1.5, scale * (7 if animal else 2))
    np.minimum(alpha, 1, out=alpha)
    alpha = np.multiply(np.clip(matte, 0, 1), alpha, out=alpha if matte.dtype == alpha.dtype else None)
    alpha *= allowed
    cv2.GaussianBlur(alpha, (0, 0), max(.5, scale * .4), dst=alpha)
    alpha *= allowed
    return alpha


def paste(rgb, portrait, guide):
    points, target = portrait['p'], guide['p']
    eyes = np.array([points[m.L_EYE].mean(0), points[m.R_EYE].mean(0)], np.float32)
    target_eyes = np.array([target[m.L_EYE].mean(0), target[m.R_EYE].mean(0)], np.float32)
    before, after = eyes[1] - eyes[0], target_eyes[1] - target_eyes[0]
    scale = float(np.linalg.norm(after) / max(np.linalg.norm(before), .01))
    output = guide['original'].copy()
    left, top, width, height = cv2.boundingRect(guide['mask'])
    if not width or not height:
        return output
    animal = guide.get('domain') == 'animal'
    if animal:
        scale *= np.clip(height / max(scale * 83, 1), .80, .96)
    angle = math.atan2(after[1], after[0]) - math.atan2(before[1], before[0])
    rotation = np.array([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]]) * scale
    matrix = np.column_stack([rotation, target_eyes.mean(0) - rotation @ eyes.mean(0)])
    region = np.s_[top:top + height, left:left + width]
    offset_x, offset_y = guide.get('offset', (0, 0))
    matrix[:, 2] -= (left + offset_x, top + offset_y)
    source_matte = portrait['animal_matte'] if animal else portrait['matte']
    color_matrix = matrix
    if 'enlarged' in portrait:
        rgb = portrait['enlarged']
        # Pixel centers of a twofold resize map x to 2*x + 0.5.
        color_matrix = matrix.copy()
        color_matrix[:, :2] *= .5
        color_matrix[:, 2] -= color_matrix[:, :2].sum(axis=1) * .5
    foreground = cv2.warpAffine(rgb, color_matrix, (width, height), flags=cv2.INTER_CUBIC,
                                borderMode=cv2.BORDER_REFLECT_101)
    matte = cv2.warpAffine(source_matte, matrix, (width, height), flags=cv2.INTER_LINEAR)
    alpha = feather_alpha(matte, guide['mask'][region], scale, animal)
    background = guide['base'][region]
    light = driver_detail.light_shift(foreground, background, alpha) if animal else None
    if light is not None:
        blended = blend_lit(foreground, background, alpha, light)
    else:
        shift = None
        valid = cv2.compare(alpha, .85, cv2.CMP_GT)
        count = cv2.countNonZero(valid)
        if count > 30:
            delta = masked_median(background, valid, count) - masked_median(foreground, valid, count)
            shift = np.clip(delta, -48, 48) * .38 if animal else np.clip(delta, -30, 30) * .15
        blended = blend_region(foreground, background, alpha, shift)
    cv2.copyTo(blended, guide['mask'][region], output[region])
    return output


def local_mouth(generated, portrait, values):
    """Restrict learned editing to the person's mouth; keep upper-face texture."""
    points=portrait['p'];base=eye_geometry(portrait['rgb'],points,values,portrait=portrait)
    center=points[m.OUTER].mean(0);width=max(18,float(np.ptp(points[m.OUTER,0]))*.9)
    height=max(10,float(np.ptp(points[m.OUTER,1]))*.8+float(values[15])*8)
    yy,xx=np.mgrid[:128,:128].astype('float32')
    center_y=center[1]+float(values[15])*4
    distance=((xx-center[0])/width)**2+((yy-center_y)/height)**2
    blend=np.clip((1-distance)*4,0,1)
    # Keep the nose and glasses, including their learned reconstruction errors,
    # outside the permitted edit instead of accepting a full-face GAN result.
    blend[yy<center[1]-max(5,float(np.ptp(points[m.OUTER,1]))*.65)]=0
    return np.clip(generated*blend[...,None]+base*(1-blend[...,None]),0,255).astype('uint8')


def predict(portrait, state, cache, slot):
    key = ('expression-prediction', slot, state)
    if key not in cache:
        if 'tensor' not in portrait:
            pixels = portrait['rgb'].astype('float32') / 127.5 - 1
            portrait['tensor'] = pixels.transpose(2, 0, 1)[None].copy()
        inputs = {'image': portrait['tensor'], 'aus': np.asarray(state, np.float32)[None]}
        result = _session.run(None, inputs)[0]
        if result.shape != (1, 3, 128, 128) or not np.isfinite(result).all():
            raise ValueError('invalid expression model output')
        cache[key] = np.clip((result[0].transpose(1, 2, 0) + 1) * 127.5, 0, 255).astype('uint8')
    return cache[key]


def jaw_action(state):
    lip_pull, parted, dropped = state[8], state[14], state[15]
    return min(parted, dropped) if lip_pull < .15 else 0.


def mouth_response(rgb, threshold):
    gray = cv2.cvtColor(rgb[76:102, 51:77], cv2.COLOR_RGB2GRAY)
    return int(np.count_nonzero(gray < threshold))


def smile_anchor(portrait, peak, cache, slot):
    key = ('smile-anchor', slot, peak)
    if key not in cache:
        source = portrait['rgb']
        normal = predict(portrait, peak, cache, slot)
        lip, eye = driver_detail.smile_response(source, normal)
        if lip < 7 and eye < 16:
            transform = cv2.getRotationMatrix2D((64, 64), 0, 1.12)
            rgb = cv2.warpAffine(source, transform, (128, 128), borderMode=cv2.BORDER_REFLECT_101)
            alternate = predict({'rgb': rgb}, peak, cache, (slot, 'alternate'))
            restored = cv2.warpAffine(alternate, cv2.invertAffineTransform(transform), (128, 128),
                                      flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
            retry_lip, retry_eye = driver_detail.smile_response(source, restored)
            if retry_lip < 60 and retry_lip > lip and retry_eye > max(eye, 12):
                normal = restored
        cache[key] = normal
    return cache[key]


def mouth_anchor(portrait, peak, cache, slot):
    """Retry a weak open-jaw response once at a different crop, never per frame."""
    key = ('jaw-anchor', slot, peak)
    if key in cache:
        return cache[key]
    source = portrait['rgb']
    threshold = np.clip(np.median(source[76:102, 51:77]) * .5, 28, 90)
    normal = predict(portrait, peak, cache, slot)
    anchor = None
    if mouth_response(normal, threshold) < 64:
        matrix = cv2.getRotationMatrix2D((64, 64), 0, 1.12)
        alternate = cv2.warpAffine(source, matrix, (128, 128), borderMode=cv2.BORDER_REFLECT_101)
        calibrated = (*peak[:14], max(peak[14], .65), max(peak[15], .6), peak[16])
        prediction = predict({'rgb': alternate}, calibrated, cache, (slot, 'alternate'))
        restored = cv2.warpAffine(prediction, cv2.invertAffineTransform(matrix), (128, 128),
                                  flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
        if mouth_response(restored, threshold) >= 100:
            anchor = restored
    cache[key] = anchor
    return anchor


def primary_opening(portrait, peak, cache, slot):
    """Reject ambiguous changes, including a naturally dark or already open mouth."""
    key = ('jaw-primary', slot, peak)
    if key not in cache:
        source = portrait['rgb']
        predicted = predict(portrait, peak, cache, slot)
        threshold = np.clip(np.median(source[76:102, 51:77]) * .5, 28, 90)
        response = mouth_response(predicted, threshold)
        minimum = max(120, mouth_response(source, threshold) + 80)
        cache[key] = predicted if minimum <= response <= 550 else None
    return cache[key]


def recover_jaw(edited, anchor, intensity, *, primary=False):
    if anchor is None or intensity <= 0:
        return edited
    if primary:
        vertical = .18 + .90 * intensity
        offset = 0
    else:
        intensity = intensity ** 1.6
        vertical = .32 + .92 * intensity
        offset = -1.8 * intensity
    transform = np.float32([[1, 0, -36], [0, vertical, 85 * (1 - vertical) + offset - 72]])
    opening = cv2.warpAffine(anchor, transform, (56, 40), flags=cv2.INTER_CUBIC,
                             borderMode=cv2.BORDER_REPLICATE)
    # Limit red saturation in the generated lips while keeping their luminance.
    region = np.s_[72:112, 36:92]
    original = cv2.cvtColor(edited[region], cv2.COLOR_RGB2YCrCb)
    colors = cv2.cvtColor(opening, cv2.COLOR_RGB2YCrCb)
    limit = np.maximum(original[..., 1].astype(np.float32), 140) + 3
    colors[..., 1] = np.rint(colors[..., 1] - .8 * np.maximum(colors[..., 1] - limit, 0))
    driver_detail.mouth_tones(colors, original)
    opening = cv2.cvtColor(colors, cv2.COLOR_YCrCb2RGB)
    rows, columns = np.ogrid[72:112, 36:92]
    radius = ((columns - 64) / 27) ** 2 + ((rows - 87) / 18) ** 2
    opacity = np.clip((1 - radius) * 2, 0, 1) * min(1., intensity * (2.8 if primary else 1.4))
    opacity *= np.clip((rows - 74) / 6, 0, 1)
    result = edited.copy()
    result[region] = edited[region] * (1 - opacity[..., None]) + opening * opacity[..., None]
    return result


def geometry_pose(portrait, values, animal):
    points = portrait['p']
    rgb = bounded_deform(portrait['rgb'], points, geometric(points, values), portrait=portrait)
    if animal:
        rgb = driver_detail.close_eyes(rgb, portrait, values[16])
        rgb = driver_detail.rest_lips(rgb, points, values)
    return rgb


def isolated_blink(portrait, values, peak):
    """Reuse this portrait's two endpoint poses without sharing across requests."""
    key = ('blink', tuple(values[:16]), peak)
    if key not in portrait:
        controls = values.copy()
        controls[16] = 0
        neutral = geometry_pose(portrait, controls, True)
        controls[16] = peak
        closed = geometry_pose(portrait, controls, True)
        window = driver_detail.blink_window(portrait['p'], neutral, closed)
        portrait[key] = neutral, closed, window
    neutral, closed, window = portrait[key]
    if not values[16]:
        return neutral
    current = closed if values[16] == np.float32(peak) else geometry_pose(portrait, values, True)
    if window is None:
        return current
    return np.rint(neutral + (current.astype(float) - neutral) * window).astype(np.uint8)


def render_frame(source, guide, driver, cache, slot):
    """Return None for missing optional infrastructure; use the normal slot fallback."""
    with _lock:
        if driver.method in LEARNED:
            try:
                if not warmup():
                    return None
            except (ImportError, OSError, RuntimeError) as exc:
                _log.warning('reviewed expression model unavailable (%s)', type(exc).__name__)
                return None
        key = ('expression-driver-portrait', slot, source.get('cutout', False))
        if key not in cache:
            cache[key] = align(source)
        portrait = cache[key]
        animal = guide.get('domain') == 'animal'
        plans, timing = _plans.get() or ({}, {})
        opening = None
        squint = 0.
        response = timing.get(id(driver)) if animal else None
        if response:
            opening, squint = response.opening, response.squint
            driver = driver.model_copy(update={'aus': response.aus})
        values = np.array(driver.aus, np.float32)
        plan, peak, allow_primary, smile = plans.get((slot, driver.method), ({}, None, False, None))
        protect = animal and driver.method in LEARNED
        smile = smile if protect else None
        blend = plan.get(driver.aus) if protect else None
        peak = peak if protect else None
        mouth_pose = driver_timing.OPEN_MOUTH if response and peak else peak
        roundness = response.roundness if response else 1.
        snarl = bool(response and response.snarl)
        resting = bool(response and response.resting)
        blink_peak = response.blink_peak if response else 0.
        contour = None
        if peak and allow_primary:
            if 'lip_contour' not in portrait:
                portrait['lip_contour'] = driver_lips.measure(portrait)
            contour = portrait['lip_contour']
        anchor = mouth_anchor(portrait, mouth_pose, cache, slot) if peak and contour is None else None
        recovered = anchor is not None
        if peak and allow_primary and contour is None and not recovered:
            anchor = primary_opening(portrait, mouth_pose, cache, slot)
        local_jaw = contour is not None or anchor is not None
        if opening is None and animal and driver.method == 'geometry-eye-v4':
            opening = driver_detail.measured_opening(guide, driver.aus)
        key = ('expression-driver-state', slot, driver.method, driver.aus, driver.gaze_x,
               blend, animal, peak, mouth_pose, anchor is not None, contour is not None,
               smile, opening, squint, roundness, snarl, resting, blink_peak)
        generated = key not in cache
        if generated:
            if driver.method == 'geometry-v1':
                rgb = (isolated_blink(portrait, values, blink_peak) if blink_peak
                       else geometry_pose(portrait, values, animal))
            elif driver.method == 'geometry-eye-v2':
                rgb = eye_geometry(portrait['rgb'], portrait['p'], values, driver.gaze_x, portrait=portrait)
                if animal:
                    rgb = driver_detail.rest_lips(rgb, portrait['p'], values)
                if animal and not driver.gaze_x:
                    rgb = driver_detail.close_eyes(rgb, portrait, values[16])
                    rgb = driver_detail.neutral_lips(rgb, portrait['p'], values, resting=resting)
            elif driver.method == 'geometry-eye-v4':
                if opening is not None:
                    values[14:16] = 0
                rgb = eye_geometry(portrait['rgb'], portrait['p'], values, driver.gaze_x,
                                   inner_brow=True, portrait=portrait)
                if opening is not None:
                    rgb = driver_detail.open_lips(rgb, portrait['p'], opening)
                    rgb = driver_detail.close_eyes(rgb, portrait, max(values[16], (opening - .5) * 2.6))
            else:
                if smile is not None:
                    if smile[14] == smile[15] == 0:
                        rgb = driver_detail.smile(portrait, portrait['rgb'], driver.aus, smile)
                        rgb = driver_detail.close_eyes(rgb, portrait, min(1., values[16] * 1.33))
                    else:
                        template = smile_anchor(portrait, smile, cache, slot)
                        rgb = driver_detail.smile(portrait, template, driver.aus, smile)
                elif local_jaw:
                    upper_key = ('jaw-upper', slot, peak)
                    if upper_key not in cache:
                        neutral = values.copy()
                        neutral[14:16] = 0
                        # A strong jaw drop also raises the upper lid in startled poses.
                        if neutral[3] >= .2 and neutral[12] >= .2 and not neutral[16]:
                            neutral[3] = min(1., neutral[3] * 2.4)
                        cache[upper_key] = eye_geometry(portrait['rgb'], portrait['p'], neutral, portrait=portrait)
                    intensity = jaw_action(driver.aus) / jaw_action(peak)
                    if not recovered:
                        intensity = sum(driver.aus[14:16]) / sum(peak[14:16])
                    if contour is not None:
                        rgb = driver_lips.articulate(cache[upper_key], contour, intensity,
                                                     roundness, snarl=snarl)
                    else:
                        rgb = recover_jaw(cache[upper_key], anchor, intensity, primary=not recovered)
                elif blend:
                    first, last, weight = blend
                    rgb = cv2.addWeighted(predict(portrait, first, cache, slot), 1 - weight,
                                          predict(portrait, last, cache, slot), weight, 0)
                else:
                    rgb = predict(portrait, driver.aus, cache, slot)
                if driver.method == 'ganimation-mouth-eye-v3' and not local_jaw:
                    rgb = local_mouth(rgb, portrait, values)
                if squint:
                    rgb = driver_detail.close_eyes(rgb, portrait, squint)
                if protect:
                    rgb = preserve_identity(rgb, portrait, values)
            cache[key] = rgb
        edited = cache[key]
        if local_jaw:
            detail_key = ('jaw-detail', slot, peak, squint)
            if detail_key not in cache:
                cache[detail_key] = upper_detail(source, portrait, edited)
            portrait = detailed_portrait(portrait, edited, cache[detail_key])
        elif animal and (smile or driver.method in ('geometry-v1', 'geometry-eye-v2')):
            # Only retain one high-resolution patch per slot, even during long blinks.
            last = ('last-upper-detail', slot)
            if last not in cache or cache[last][0] is not edited:
                cache[last] = (edited, upper_detail(source, portrait, edited))
            portrait = detailed_portrait(portrait, edited, cache[last][1])
    out = paste(edited, portrait, guide)
    return Image.fromarray(out), {'driver': driver.method, 'driver_state_generated': generated,
                                  'interpolated': blend is not None and not local_jaw and smile is None,
                                  'smile_local': smile is not None,
                                  'jaw_recovered': recovered, 'jaw_local': local_jaw,
                                  'lip_contour': contour is not None,
                                  'folded_triangles': 0,
                                  'borrowed_template_mouth_interior': False, 'fixed_pixel_max_error': 0}
