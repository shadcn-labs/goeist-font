"""Geometry checks on compiled fonts: exposed sharp corners and interpolation kinks.

Both read the TrueType outlines a user gets, not the sources, so they also
catch what overlap, compilation and interpolation do to a rounded design.
"""
from __future__ import annotations

import math

import pathops
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

from rounding import CubicRecorder

# A corner turning less than this is a quantization artefact, not a sharp
# corner: integer coordinates turn a Thin weight's 2-unit flat into 20-30°.
SHARP_TURN = 45
# A join between two curves whose point lies within this many units of the
# line through its two handles is smooth as drawn: rounding a short handle
# (1-2 units on a small fillet) to the grid can still turn it 45°.
GRID_SLACK = 1.0
# A join smooth in every master that bends more than this between masters.
# fontTools' interpolatable reports a kink from about 12° by default.
KINK_DEGREES = 10.0


def _turn(u, v):
    return math.degrees(math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1]))


def _direction(p, points):
    for q in points:
        if math.dist(p, q) > 1e-6:
            return q[0] - p[0], q[1] - p[1]
    return None


def _corners(contour):
    """(on-curve point, signed turn in degrees) at every segment join."""
    start = contour[0][1][0]
    segments, previous = [], start
    for operator, points in contour[1:]:
        segments.append([previous, *points])
        previous = points[-1]
    if math.dist(previous, start) > 1e-6:
        segments.append([previous, start])
    for before, after in zip(segments[-1:] + segments[:-1], segments):
        incoming = _direction(before[-1], list(reversed(before[:-1])))
        outgoing = _direction(after[0], after[1:])
        if incoming and outgoing:
            if len(before) > 2 and len(after) > 2 and _on_handle_line(before[-2], after[0], after[1]):
                continue
            yield after[0], _turn((-incoming[0], -incoming[1]), outgoing)


def _on_handle_line(a, p, b):
    """True if `p` lies between handles `a` and `b`, within GRID_SLACK of their line."""
    ab, ap = (b[0] - a[0], b[1] - a[1]), (p[0] - a[0], p[1] - a[1])
    length = math.hypot(*ab)
    if length < 1e-9:
        return False
    along = (ap[0] * ab[0] + ap[1] * ab[1]) / length
    return 0 <= along <= length and abs(ap[0] * ab[1] - ap[1] * ab[0]) / length <= GRID_SLACK


def sharp_corners(font: TTFont, skip=frozenset()):
    """{glyph: [(x, y, turn)]} convex corners of the filled ink (the nonzero
    union of every contour and component) that turn SHARP_TURN° or more."""
    glyph_set = font.getGlyphSet()
    found = {}
    for name in font.getGlyphOrder():
        if name in skip:
            continue
        path = pathops.Path()
        glyph_set[name].draw(path.getPen(glyphSet=glyph_set))
        recording = CubicRecorder()
        # Counter-clockwise outer contours: ink is always on the left, so a
        # convex corner of the ink is a left turn.
        pathops.simplify(path, clockwise=False).draw(recording)
        contour, corners = [], []
        for operator, points in recording.value:
            if operator == "moveTo":
                contour = [(operator, points)]
            elif operator in ("closePath", "endPath"):
                corners += [(round(x), round(y), round(turn)) for (x, y), turn in _corners(contour)
                            if turn >= SHARP_TURN]
            else:
                contour.append((operator, points))
        if corners:
            found[name] = corners
    return found


def instance(path, location):
    return instantiateVariableFont(TTFont(path), location)


def _points(font):
    glyf = font["glyf"]
    result = {}
    for name in font.getGlyphOrder():
        glyph = glyf[name]
        if glyph.isComposite() or glyph.numberOfContours <= 0:
            continue
        coordinates, ends, flags = glyph.getCoordinates(glyf)
        result[name] = (list(coordinates), list(ends), [flag & 1 for flag in flags])
    return result


def _bend(p, q, r):
    a, b = (q[0] - p[0], q[1] - p[1]), (r[0] - q[0], r[1] - q[1])
    if math.hypot(*a) < 1e-9 or math.hypot(*b) < 1e-9:
        return None, 0.0
    return abs(_turn(a, b)), min(math.hypot(*a), math.hypot(*b))


def interpolation_kinks(path, masters, between):
    """{glyph: [(x, y, degrees)]} on-curve points beside at least one off-curve
    handle that are smooth (within 0.6°, arms 4+ units long) at every master
    location and bend more than KINK_DEGREES at a location between them.
    `masters` and `between` are lists of {axis tag: value} locations."""
    master_points = [_points(instance(path, location)) for location in masters]
    between_points = [_points(instance(path, location)) for location in between]
    found = {}
    for name, (coordinates, ends, on_curve) in master_points[0].items():
        start = 0
        for end in ends:
            size = end - start + 1
            for k in range(size):
                i, p, r = start + k, start + (k - 1) % size, start + (k + 1) % size
                if not on_curve[i] or (on_curve[p] and on_curve[r]):
                    continue
                smooth = True
                for points in master_points:
                    bend, arm = _bend(*(points[name][0][j] for j in (p, i, r)))
                    if bend is None or bend > 0.6 or arm < 4:
                        smooth = False
                        break
                if not smooth:
                    continue
                worst = max(_bend(*(points[name][0][j] for j in (p, i, r)))[0] or 0.0 for points in between_points)
                if worst > KINK_DEGREES:
                    x, y = coordinates[i]
                    found.setdefault(name, []).append((round(x), round(y), round(worst, 1)))
            start = end + 1
    return found
