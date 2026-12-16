"""Piecewise affine deformation for the small, aligned expression driver only."""
import cv2
import numpy as np


class FoldedMeshError(ValueError):
    """The requested displacement inverts one or more significant triangles."""


def triangles(points, width, height):
    points = np.clip(points, [.1, .1], [width-1.1, height-1.1]).astype('float32')
    subdivision = cv2.Subdiv2D((0, 0, width, height))
    distances = np.linalg.norm(points[:, None] - points[None, :], axis=2)
    excluded = np.zeros(len(points), dtype=bool)
    indices = {}
    for index, point in enumerate(points):
        if not excluded[index]:
            coordinate = tuple(map(float, point))
            subdivision.insert(coordinate)
            indices[coordinate] = index
            excluded |= distances[index] <= .15
    result = []
    for triangle in subdivision.getTriangleList().reshape(-1, 3, 2).tolist():
        vertices = [indices.get(tuple(point)) for point in triangle]
        if None not in vertices and len(set(vertices)) == 3:
            result.append(vertices)
    return result


def signed_area(vertices):
    first = vertices[:, 1] - vertices[:, 0]
    second = vertices[:, 2] - vertices[:, 0]
    return first[:, 0] * second[:, 1] - first[:, 1] * second[:, 0]


def warp(rgb, before, after, *, portrait=None):
    height, width = rgb.shape[:2]
    cached = portrait.get('triangulation') if portrait is not None else None
    if cached is not None and cached[0] == (width, height) and np.array_equal(cached[1], before):
        indices = cached[2]
    else:
        indices = np.asarray(triangles(before, width, height), dtype=np.intp)
        if not indices.size:
            raise ValueError('empty expression mesh')
        if portrait is not None:
            portrait['triangulation'] = ((width, height), before.copy(), indices)
    source = before[indices]
    target = np.clip(after, [.1, .1], [width-1.1, height-1.1]).astype('float32')[indices]
    initial, final = signed_area(source), signed_area(target)
    if np.any((initial * final < 0) & (np.abs(initial) > .5) & (np.abs(final) > .5)):
        raise FoldedMeshError('expression driver mesh folded')
    result = rgb.copy()
    opaque = np.ones((height, width), np.float32)
    # Coordinates are clipped positive. Floor both bounds just as
    # boundingRect does, then round each polygon relative to its own origin.
    low = target.min(axis=1).astype(np.int32)
    high = target.max(axis=1).astype(np.int32) + 1
    local = target - low[:, None].astype(np.float32)
    vertices = np.rint(local).astype(np.int32)
    moving = np.any(source != target, axis=(1, 2)).tolist()
    touched = np.zeros((height, width), np.uint8)
    for i, ((left, top), (right, bottom)) in enumerate(zip(low.tolist(), high.tolist())):
        region = np.s_[top:bottom, left:right]
        # A stationary triangle may still cover a previously displaced edge.
        # Keep last-writer ordering at those edges, skip untouched regions.
        if not moving[i] and not cv2.countNonZero(touched[region]):
            continue
        rows, span = bottom - top, right - left
        coverage = np.zeros((rows, span), np.uint8)
        cv2.fillPoly(coverage, [vertices[i]], 255)
        if not moving[i]:
            cv2.copyTo(rgb[region], coverage, result[region])
            continue
        cv2.bitwise_or(touched[region], coverage, dst=touched[region])
        transform = cv2.getAffineTransform(source[i], local[i])
        colors = cv2.warpAffine(rgb, transform, (span, rows), borderMode=cv2.BORDER_REFLECT_101)
        alpha = cv2.warpAffine(opaque, transform, (span, rows))
        cv2.copyTo(rgb[region], cv2.bitwise_and(coverage, cv2.compare(alpha, .5, cv2.CMP_LT)), colors)
        cv2.copyTo(colors, coverage, result[region])
    return result
