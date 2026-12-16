"""Local adjustments in the driver's 128-pixel, eye-aligned portrait."""
import cv2
import numpy as np

from . import expression_math as mesh


def clean_chin(plate, mask):
    """Suppress residual tongue colour and dark wedges on a clean animal plate."""
    height, width = mask.shape
    if min(width, height) < 48 or cv2.countNonZero(mask) < .55 * mask.size:
        return plate
    grid = cv2.resize(plate, (40, 40), interpolation=cv2.INTER_AREA).astype(np.float32)
    valid = cv2.resize(mask, (40, 40), interpolation=cv2.INTER_NEAREST) > 0
    # Estimate the fur on either side of the chin away from the original mouth.
    sides = []
    for columns in (slice(4, 11), slice(29, 36)):
        samples = grid[21:30, columns][valid[21:30, columns]]
        if len(samples) < 30:
            return plate
        sides.append(np.median(samples, axis=0))
    if np.max(np.abs(sides[0] - sides[1])) > 90:
        return plate
    y, x = np.mgrid[:40, :40].astype(np.float32)
    mix = np.clip((x - 7) / 25, 0, 1)[..., None]
    target = sides[0] + (sides[1] - sides[0]) * mix
    delta = grid - target
    redness = delta[..., 0] - .65 * delta[..., 1] - .35 * delta[..., 2]
    shadow = -cv2.cvtColor(delta, cv2.COLOR_RGB2GRAY)
    anomaly = np.clip(np.maximum((redness - 6) / 15, (shadow - 33) / 48), 0, 1)
    region = np.clip((y - 23) / 6, 0, 1) * np.clip(2.2 - ((x - 19.5) / 10) ** 2, 0, 1)
    strength = anomaly * valid * region
    if strength.sum() < 4:
        return plate
    strength = cv2.GaussianBlur(strength, (5, 5), .9) * .90
    shift = cv2.resize(np.clip(-delta, -88, 88) * strength[..., None], (width, height))
    corrected = cv2.add(plate, shift, dtype=cv2.CV_8U)
    corrected[mask == 0] = plate[mask == 0]
    return corrected


def light_shift(foreground, background, alpha):
    """Match broad lighting from the clean plate, without copying texture or props."""
    height, width = alpha.shape
    if min(height, width) < 12:
        return None
    size = (min(width, 32), min(height, 32))
    face = cv2.resize(foreground, size, interpolation=cv2.INTER_AREA).astype(np.float32)
    plate = cv2.resize(background, size, interpolation=cv2.INTER_AREA).astype(np.float32)
    opacity = cv2.resize(alpha, size, interpolation=cv2.INTER_AREA).astype(np.float32)
    light = cv2.cvtColor(face, cv2.COLOR_RGB2GRAY)
    # Eyes, dark lenses and moving teeth should not change the estimated skin tone.
    midtones = np.clip((light - 40) / 55, 0, 1) * np.clip((250 - light) / 32, 0, 1)
    weight = opacity * midtones
    if weight.sum() < opacity.size * .05:
        return None
    sigma = min(size) * .16
    support = cv2.GaussianBlur(weight, (0, 0), sigma)
    delta = cv2.GaussianBlur((plate - face) * weight[..., None], (0, 0), sigma)
    delta /= np.maximum(support[..., None], .06)
    # Correct the soft perimeter more than the expression-bearing center.
    strength = (.76 - .36 * opacity) * (.12 + .88 * midtones)
    luma = cv2.cvtColor(delta, cv2.COLOR_RGB2GRAY)[..., None]
    tint = np.clip(delta - luma, -38, 38)
    shift = (np.clip(luma, -75, 75) + 1.1 * tint) * strength[..., None]
    return cv2.resize(shift, (width, height), interpolation=cv2.INTER_LINEAR)


def apply_light(foreground, shift):
    result = cv2.add(foreground, shift, dtype=cv2.CV_32F)
    return np.clip(result, 0, 255, out=result)


def relight(foreground, background, alpha):
    shift = light_shift(foreground, background, alpha)
    return apply_light(foreground, shift) if shift is not None else None


def rest_lips(rgb, points, values):
    """Bring slightly parted lips together for an intended closed-mouth pose."""
    if values[8] > .25 or max(values[13:16]) > .05:
        return rgb
    upper, lower = points[[13, 14]]
    gap = float(lower[1] - upper[1])
    center = (upper + lower) * .5
    if not (1.8 <= gap <= 7 and abs(upper[0] - lower[0]) < 3
            and 56 < center[0] < 72 and 79 < center[1] < 91):
        return rgb
    left, right = points[[78, 308]]
    half = min(center[0] - left[0], right[0] - center[0])
    if not (9 <= half <= 26 and abs(left[1] - right[1]) < 6):
        return rgb
    y, x = np.mgrid[70:106, 29:99].astype(np.float32)
    weight = np.maximum(0, 1 - ((x - center[0]) / half) ** 2)
    seam = center[1] * weight + (left[1] + right[1]) * .5 * (1 - weight)
    distance = y - seam
    shift = .49 * gap * np.tanh(distance * 1.8) * weight
    shift *= np.clip(1 - (distance / 10) ** 2, 0, 1) ** 2
    result = rgb.copy()
    result[70:106, 29:99] = cv2.remap(rgb, x, y + shift, cv2.INTER_CUBIC)
    return result


def neutral_lips(rgb, points, values, *, resting=False):
    """Relax a smile in a neutral stare or an explicitly calibrated resting pose."""
    if np.any(values[6:8] > .05) or np.any(values[9:16] > .05):
        return rgb
    if values[8] > (.25 if resting else .05):
        return rgb
    if resting and values[16] < .8:
        return rgb
    if not resting and (values[3] < .65 or values[16] > .1):
        return rgb
    corners = points[[61, 291]]
    center = points[[13, 14]].mean(0)
    half = float(corners[1, 0] - corners[0, 0]) * .5
    if not 11 <= half <= 26 or abs(corners[0, 1] - corners[1, 1]) > 6:
        return rgb
    lift = float(center[1] - corners[:, 1].mean())
    if resting:
        lift += 2 * values[8]
    if lift <= .5:
        return rgb
    y, x = np.mgrid[72:105, 29:99].astype(np.float32)
    across = np.abs(x - center[0]) / half
    weight = np.clip(2.5 - 1.5 * across, 0, 1) * np.minimum(across, 1) ** 1.6
    weight *= np.clip(1 - ((y - center[1]) / 12) ** 2, 0, 1) ** 2
    mapped = y - weight * min(4., lift + .5)
    result = rgb.copy()
    result[72:105, 29:99] = cv2.remap(rgb, x, mapped, cv2.INTER_CUBIC)
    return result


def smile_peak(states):
    """A single anchor is appropriate only when all smile controls rise together."""
    peak = max(states, key=lambda s: (s[8], s[16], s[14]))
    if peak[8] < .55 or peak[16] < .5 or peak[4] < .25:
        return None
    changing = (4, 8, 14, 15, 16)
    for state in states:
        if any(value and i not in changing for i, value in enumerate(state)):
            return None
        ratio = state[8] / peak[8]
        if any(state[i] > peak[i] or abs(state[i] - ratio * peak[i]) > .12 for i in changing):
            return None
    return peak


def smile_response(source, predicted):
    delta = cv2.absdiff(source, predicted)
    return float(delta[76:103, 38:90].mean()), float(delta[40:53, 32:96].mean())


def smile(portrait, anchor, state, peak):
    """Retain the original glasses, nose and cheeks around the animated regions."""
    source = portrait['rgb']
    result = source.copy()
    # Avoid brightening opaque lenses when the model guesses hidden eyes.
    gray = cv2.cvtColor(source, cv2.COLOR_RGB2GRAY)
    for cx in (42, 86):
        if np.median(gray[42:51, cx-7:cx+8]) < 30:
            continue
        y, x = np.ogrid[35:57, cx-16:cx+16]
        edge = ((x - cx) / 15) ** 2 + ((y - 46) / 9) ** 2
        level = state[16] / peak[16]
        weight = np.clip(2 * (1 - edge), 0, 1) * level ** 1.35
        region = np.s_[35:57, cx-16:cx+16]
        result[region] = source[region] + cv2.subtract(
            anchor[region], source[region], dtype=cv2.CV_32F) * weight[..., None]
    lift = state[8] / peak[8]
    opening = state[14] / peak[14] if peak[14] else lift
    y, x = np.ogrid[71:111, 28:100]
    radial = ((x - 64) / 35) ** 2 + ((y - 86) / 18) ** 2
    weight = np.clip(2.2 * (1 - radial), 0, 1) * np.clip((y - 71) / 5, 0, 1)
    weight *= min(1., lift * 1.7)
    region = np.s_[71:111, 28:100]
    if not peak[14] and not peak[15]:
        # A closed smile should not expose teeth or add marks below the lip.
        y, x = np.mgrid[71:111, 28:100].astype(np.float32)
        points = portrait['p']
        center = points[[13, 14]].mean(0)
        reach = np.clip(np.abs(x - center[0]) / 18, 0, 1)
        rise = state[8] * 5 * reach ** 1.7 * np.exp(-((y - center[1]) / 12) ** 2)
        gap = np.clip(points[14, 1] - points[13, 1], 0, 6)
        close = gap * .42 * np.tanh(y - center[1]) * (1 - reach ** 2)
        close *= np.exp(-((y - center[1]) / 9) ** 2)
        mouth = cv2.remap(source, x, (y + rise + close).astype(np.float32), cv2.INTER_CUBIC)
        result[region] = source[region] * (1 - weight[..., None]) + mouth * weight[..., None]
        return result
    vertical = .45 + .55 * opening
    horizontal = .82 + .18 * lift
    transform = np.float32([[horizontal, 0, 64 * (1-horizontal) - 28],
                            [0, vertical, 85 * (1-vertical) + 2 * (1-lift) - 71]])
    mouth = cv2.warpAffine(anchor, transform, (72, 40), flags=cv2.INTER_CUBIC,
                           borderMode=cv2.BORDER_REPLICATE)
    result[region] = source[region] * (1 - weight[..., None]) + mouth * weight[..., None]
    return result


def mouth_tones(colors, original):
    """Soften clipped shadows and lower-tooth highlights only inside the opening."""
    y, x = np.ogrid[72:112, 36:92]
    radius = ((x - 64) / 19) ** 2 + ((y - 90) / 14) ** 2
    weight = np.clip(2 * (1 - radius), 0, 1)
    luma = colors[..., 0].astype(np.float32)
    exposure = np.clip(np.median(original[7:26, 14:42, 0]) / 145, .45, 1)
    shadow = np.clip(1 - luma / 60, 0, 1) ** 2
    lower = np.clip((y - 86) / 10, 0, 1)
    # Lift the floor of the mouth without flattening the shadow under the top lip.
    floor = np.clip((y - 84) / 10, 0, 1) * np.clip(1 - ((x - 64) / 16) ** 2, 0, 1)
    lift = shadow * exposure * (15 + 53 * floor)
    highlight = np.maximum(luma - 104, 0) * lower * .92
    # A faint neutral highlight surrounded by dark pixels is often a tooth.
    # Keep edges soft and leave the surrounding skin chroma untouched.
    chroma = np.abs(colors[..., 1:].astype(np.float32) - 128).max(axis=2)
    neutral = np.clip((24 - chroma) / 15, 0, 1)
    inner = np.clip(2 - ((x - 64) / 10) ** 2 - ((y - 86) / 5) ** 2, 0, 1)
    contrast = np.clip((luma - cv2.GaussianBlur(luma, (11, 11), 3)) / 20, 0, 1)
    glint = inner * neutral * contrast * np.clip((160 - luma) / 40, 0, 1)
    glint = cv2.GaussianBlur(glint, (3, 3), .75)
    # Reduce the grain of small existing tooth highlights, without adding
    # light to a closed mouth or replacing the person's own teeth.
    ridge = inner * neutral * np.clip((luma - 54) / 33, 0, 1) * np.clip((177 - luma) / 45, 0, 1)
    smooth = cv2.GaussianBlur(luma, (5, 3), .85)
    detail = np.clip(smooth - luma, -28, 28) * .74
    luma += ridge * (25 + detail)
    colors[..., 0] = np.rint(luma + weight * (lift + 34 * glint - highlight)).clip(0, 255)
    colors[..., 1] = np.rint(colors[..., 1] + weight * shadow * floor * 19).clip(0, 255)
    colors[..., 2] = np.rint(colors[..., 2] - weight * (glint * 4 + ridge * 5)).clip(0, 255)


def measured_opening(guide, state):
    """Refine a geometric yawn using only aggregate motion from the template."""
    if min(state[14], state[15]) <= 0:
        return None
    points = guide['p']
    width = np.linalg.norm(points[mesh.L_EYE].mean(0) - points[mesh.R_EYE].mean(0))
    x, y = np.rint(points[mesh.OUTER].mean(0)).astype(int)
    rx, ry = round(width * .33), round(width * .40)
    original = guide.get('reference_rgb', guide['original'])
    if rx < 5 or x-rx < 0 or y-ry < 0 or x+rx > original.shape[1] or y+ry > original.shape[0]:
        return None
    gray = cv2.cvtColor(original[y-ry:y+ry, x-rx:x+rx], cv2.COLOR_RGB2GRAY)
    fraction = np.count_nonzero(gray < 80) / gray.size
    if fraction > .8:
        return None
    return round(min(.9, max(0., (fraction - .025) * 1.8)), 3)


def blink_window(points, neutral, peak):
    """Constrain an isolated blink to its sockets only when both lids are visible."""
    if neutral.shape != (128, 128, 3) or peak.shape != neutral.shape:
        return None
    y, x = np.ogrid[:128, :128]
    distance = np.full((128, 128), np.inf)
    change = cv2.absdiff(neutral, peak)
    for group in (mesh.L_EYE, mesh.R_EYE):
        eye = points[group]
        cx, cy = eye.mean(axis=0)
        width = .60 * np.ptp(eye[:, 0])
        height = .90 * np.ptp(eye[:, 1])
        if not (5 < width < 17 and 1 < height < 11 and 18 < cx < 110 and 14 < cy < 100):
            return None
        radius = np.sqrt(((x - cx) / max(6., width))**2 + ((y - cy) / max(4., height))**2)
        if change[radius <= 1].mean() < 5:
            return None
        np.minimum(distance, radius, out=distance)
    # Keep every pixel in the inner region. Fade to the same open-eye pose
    # across the surrounding 0.65 radii, with zero slope at both joins.
    t = np.clip((distance - 1.30) / .65, 0, 1)
    return (1 - t*t*(3-2*t))[..., None]


def close_eyes(rgb, portrait, closure):
    """Narrow only the visible lids. Leave frames and dark sunglasses in place."""
    if closure < .4:
        return rgb
    amount = min(1., (closure - .4) / .45)
    source = portrait['rgb']
    result = rgb.copy()
    for group in (mesh.L_EYE, mesh.R_EYE):
        eye = portrait['p'][group]
        cx, cy = eye.mean(0)
        radius = float(np.ptp(eye[:, 0])) * .52
        height = float(np.ptp(eye[:, 1])) * .6
        if not (6 < radius < 14 and 1.5 < height < 6 and 18 < cx < 110 and 14 < cy < 114):
            continue
        x0, y0 = round(cx) - 15, round(cy) - 10
        region = np.s_[y0:y0+20, x0:x0+30]
        gray = cv2.cvtColor(source[region], cv2.COLOR_RGB2GRAY)
        if np.median(gray[7:14, 9:21]) < 30:
            result[region] = source[region]
            continue
        y, x = np.mgrid[y0:y0+20, x0:x0+30].astype(np.float32)
        side = (x - cx) / radius
        taper = np.clip(1 - side ** 2, 0, 1)
        seam = cy + .9 * taper
        delta = y - seam
        travel = height * 1.1 * taper ** .55
        sample_y = y + np.where(delta < 0, -travel, travel)
        lid = cv2.remap(source, x, sample_y.astype(np.float32), cv2.INTER_CUBIC,
                        borderMode=cv2.BORDER_REFLECT_101)
        crease = np.exp(-delta ** 2 / .8) * .55 * taper ** .4
        weight = np.clip((height + 2 - np.abs(delta)) / 2, 0, 1) * np.minimum(taper * 3, 1) * amount
        weight[(gray < 75) & (np.abs(y - cy) > height)] = 0
        patch = lid * (1 - crease[..., None])
        result[region] = rgb[region] * (1 - weight[..., None]) + patch * weight[..., None]
    return result


def open_lips(rgb, points, intensity):
    """Separate closed lips by stretching the original seam, with no donor pixels."""
    if intensity <= 0:
        return rgb
    inner = points[[78, 308]]
    width = float(inner[1, 0] - inner[0, 0])
    if not 18 <= width <= 55 or abs(inner[0, 1] - inner[1, 1]) > 8:
        return rgb
    center = points[[13, 14]].mean(0)
    if not (53 <= center[0] <= 75 and 76 <= center[1] <= 94):
        return rgb
    y, x = np.mgrid[71:110, 30:98].astype(np.float32)
    side = (x - center[0]) / (.52 * width)
    profile = np.maximum(0, 1 - side ** 2)
    seam = center[1] * profile + inner[:, 1].mean() * (1 - profile)
    distance = y - seam
    gap = 11.8 * intensity * profile ** .72
    fade = np.clip((y - 71) / 7, 0, 1) * np.clip((109 - y) / 12, 0, 1)
    position = np.clip(distance / np.maximum(gap, .1), -1, 1)
    sample_y = y - gap * position * fade
    patch = cv2.remap(rgb, x, sample_y.astype(np.float32), cv2.INTER_CUBIC,
                      borderMode=cv2.BORDER_REFLECT_101)
    inside = np.clip((gap - np.abs(distance)) / 2, 0, 1) * fade
    # The lower lip catches more light. Blur across the seam to avoid turning
    # sampling noise into vertical lines when a nearly closed mouth opens.
    lower = np.clip((position - .05) * 1.25, 0, 1) * profile
    # Keep the upper cavity shaded, with warmer reflected light below the seam.
    softened = cv2.GaussianBlur(patch, (9, 3), 2)
    shaded = softened * (.34 + .48 * lower[..., None])
    shaded += lower[..., None] * np.float32([26, 9, 11])
    np.minimum(shaded, 255, out=shaded)
    patch = np.rint(patch * (1 - inside[..., None]) + shaded * inside[..., None])
    result = rgb.copy()
    result[71:110, 30:98] = patch
    return result
