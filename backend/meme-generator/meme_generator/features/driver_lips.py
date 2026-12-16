"""Animate reliable frontal lip contours in the existing eye-aligned portrait."""
from dataclasses import dataclass

import cv2
import numpy as np

from .expression_math import INNER


@dataclass(frozen=True)
class Contour:
    upper: np.ndarray
    lower: np.ndarray
    tint: np.ndarray


def measure(portrait):
    """Return None for tilted, clipped, occluded or already wide-open mouths."""
    if 'matte' not in portrait:
        return None
    points = portrait['p']
    ring = points[INNER]
    if not np.isfinite(ring).all():
        return None
    upper = ring[:11]
    lower = np.concatenate((ring[:1], ring[:9:-1]))
    if (np.any(np.diff(upper[:, 0]) <= .05) or np.any(np.diff(lower[:, 0]) <= .05)
            or ring[:, 1].min() < 76 or ring[:, 1].max() > 94):
        return None
    left, right = upper[0], upper[-1]
    width = right[0] - left[0]
    if not (23 <= width <= 46 and 39 < left[0] < 55 and 73 < right[0] < 90
            and abs(left[1] - right[1]) < 5 and abs(upper[5, 0] - 64) < 5
            and -1 <= lower[5, 1] - upper[5, 1] <= 6):
        return None
    x0, x1 = round(left[0]), round(right[0])
    if np.mean(portrait['matte'][79:94, x0:x1] > .85) < .97:
        return None
    rgb = portrait['rgb']
    x = np.arange(x0 + 3, x1 - 2)
    top = np.interp(x, *upper.T)
    bottom = np.interp(x, *lower.T)
    if (top - bottom).max() > 1 or (bottom - top).max() > 7:
        return None
    # Use the person's actual lower lip for the hue of the reflected light.
    lip = rgb[np.rint(bottom + 2).astype(int), x]
    tint = np.median(lip, axis=0).astype(np.float32)
    light = cv2.cvtColor(rgb[76:97, x0:x1], cv2.COLOR_RGB2GRAY)
    if not 45 < tint[0] < 250 or np.ptp(light) < 24 or np.mean(light < 36) > .25:
        return None
    return Contour(upper, lower, tint)


def _edge(x, curve):
    return np.interp(x, *curve.T).astype(np.float32)


def articulate(rgb, contour, level, roundness=1., *, snarl=False):
    """Move the two lip margins separately and shade only the newly exposed area."""
    if level <= 0:
        return rgb
    level = min(1., level)
    left, right = contour.upper[[0, -1], 0]
    mid = (left + right) * .5
    span = (right - left) * .5
    y, x = np.mgrid[72:112, 30:98].astype(np.float32)
    side = (x - mid) / span
    # Draw the corners together as the jaw drops. Join the cheeks continuously.
    falloff = np.clip(1 - ((y - 85) / 13) ** 2, 0, 1)
    pinch = np.clip(2 - np.abs(side), 0, 1) * falloff
    if snarl:
        pinch *= np.clip(np.minimum(x - 30, 97 - x) / 6, 0, 1)
    # A snarl pulls the corners apart instead of rounding them for a shout.
    squeeze = -.075 if snarl else .10 + .18 * roundness
    sample_x = x + level * squeeze * (x - mid) * pinch
    top = _edge(sample_x, contour.upper)
    base = np.maximum(top, _edge(sample_x, contour.lower))
    horizontal = (sample_x - mid) / span
    envelope = np.maximum(0, 1 - horizontal ** 2) ** .57
    travel = envelope * level * np.clip(span * .96, 13.5, 18.5)
    # A smile has elevated commissures. A shout straightens them as the
    # lower jaw descends. Retain the slope between the two corners.
    lift = contour.upper[5, 1] - contour.upper[[0, -1], 1].mean()
    corner = np.minimum(1, np.abs(horizontal)) ** 1.6
    corner *= np.clip(2.2 - np.abs(horizontal) * 1.25, 0, 1)
    drop = level * roundness * np.clip(4 + lift, 2, 7) * corner
    if snarl:
        # Raise the upper lip either side of its central bow. Keep the
        # commissures connected and do not manufacture a row of teeth.
        wings = np.exp(-((np.abs(horizontal) - .52) / .28) ** 2)
        drop = level * np.clip(lift + 1.5, 0, 5) * corner
        drop -= level * envelope * (1.2 + 2.1 * wings)
        travel *= .83 + .18 * wings
    # The upper lip rises less than the lower lip falls.
    upper_y = top - travel * .30 + drop
    lower_y = base + travel * .70 + drop
    height = np.maximum(lower_y - upper_y, .01)
    position = np.clip((y - upper_y) / height, 0, 1)
    offset = travel * (.30 - position) - drop
    fade = np.clip((y - 72) / 6, 0, 1) * np.clip((111 - y) / 10, 0, 1)
    if snarl:
        fade *= np.clip(np.minimum(x - 30, 97 - x) / 6, 0, 1)
    patch = cv2.remap(rgb, sample_x.astype(np.float32), (y + offset * fade).astype(np.float32),
                      cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT_101)
    inside = np.clip(np.minimum(y - upper_y, lower_y - y) / 1.25, 0, 1)
    inside *= np.clip(travel / 3, 0, 1) * fade
    # Broad occlusion under the upper lip, soft reflected light below.
    floor = np.clip((position - .55 - .34 * horizontal ** 2) * 6, 0, 1)
    floor *= np.clip(1 - horizontal ** 2, 0, 1) * np.clip(2.4 - 1.9 * position, 0, 1)
    shade = (.15 + .18 * position + .43 * floor) * (.64 + .36 * envelope)
    color = shade[..., None] * contour.tint
    color += floor[..., None] * np.float32([19, 8, 12])
    color += np.float32([4, 3, 5])
    patch = patch + inside[..., None] * (color - patch)
    result = rgb.copy()
    result[72:112, 30:98] = np.clip(np.rint(patch), 0, 255).astype(np.uint8)
    return result
