#!/usr/bin/env python3
"""Build editable Goeist family sources with compatible, stem-relative cubic fillets.

All geometry is computed in source units, without a Glyphs.app filter.
Overlapping or self-crossing shapes are merged wherever every master merges
alike; elsewhere winding tests distinguish exposed ink corners from
construction corners. Components that do not overlap and interpolation
correspondence are retained. Fractional coordinates deliberately survive
source serialization. Fillet radii and optical corrections come from the
family's profile in families.py.
"""
from __future__ import annotations

import argparse
import copy
import itertools
import json
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from fontTools.pens.basePen import BasePen
from glyphsLib import GSFont
from glyphsLib.classes import (CURVE, LINE, OFFCURVE, GSAnchor, GSAxis, GSComponent, GSFeature, GSFontMaster,
                               GSLayer, GSNode, GSPath)
from glyphsLib.builder.transformations.propagate_anchors import propagate_all_anchors
from glyphsLib.filters.eraseOpenCorners import EraseOpenCornersPen
from glyphsLib.types import Point
import pathops
from fontTools.misc.roundTools import otRound

from families import FAMILIES, FONT_VERSION, FONT_VERSION_STRING, SOFT, Family, Profile

EPSILON = 1e-9
FLATNESS = 0.08
# Designer (name ID 9) is the first AUTHORS.txt entry; Goeist is developed under Shadcn Labs.
MANUFACTURER = "Shadcn Labs"
MANUFACTURER_URL = "https://shadcn-labs.com/font"
DESIGNER_URL = "https://github.com/Aniket-508"
# OS/2 achVendID for Shadcn Labs (not yet in Microsoft's vendor registry).
VENDOR_ID = "CNLB"


class GeometryError(ValueError):
    """A source outline cannot be transformed safely; never silently discard it."""


def add(a, b, scale=1.0):
    return a[0] + b[0] * scale, a[1] + b[1] * scale


def sub(a, b):
    return a[0] - b[0], a[1] - b[1]


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def unit(v):
    length = math.hypot(*v)
    if length < EPSILON:
        raise GeometryError("Zero-length tangent")
    return v[0] / length, v[1] / length


def lerp(a, b, t):
    return add(a, sub(b, a), t)


def point(node):
    return float(node.position.x), float(node.position.y)


def split(points, t):
    """de Casteljau subdivision; lines and cubics share the same code."""
    rows = [list(points)]
    while len(rows[-1]) > 1:
        rows.append([lerp(a, b, t) for a, b in zip(rows[-1], rows[-1][1:])])
    return tuple(row[0] for row in rows), tuple(row[-1] for row in reversed(rows))


def section(points, start, end):
    if not 0 <= start <= end <= 1:
        raise GeometryError(f"Invalid segment interval {start}, {end}")
    left = split(points, end)[0] if end < 1 else points
    return split(left, start / end)[1] if start > 0 and end > 0 else left


def evaluate(points, t):
    return split(points, t)[0][-1]


def tangent(points, end=False):
    p = points[-1] if end else points[0]
    candidates = reversed(points[:-1]) if end else iter(points[1:])
    for q in candidates:
        v = sub(p, q) if end else sub(q, p)
        if math.hypot(*v) > EPSILON:
            return unit(v)
    raise GeometryError("Segment has no nonzero tangent")


def flatten(points, tolerance=FLATNESS):
    """Return (parameter, position) pairs, bounding chord error adaptively."""
    output = [(0.0, points[0])]

    def visit(curve, t0, t1, depth):
        chord = sub(curve[-1], curve[0])
        length = math.hypot(*chord)
        error = max((abs(cross(sub(p, curve[0]), chord)) / length
                     if length > EPSILON else math.dist(p, curve[0]))
                    for p in curve[1:-1]) if len(curve) > 2 else 0
        # Length excess catches collinear reversing handles, not just flatness.
        excess = sum(math.dist(a, b) for a, b in zip(curve, curve[1:])) - length
        if depth >= 18 or (error <= tolerance and excess <= tolerance):
            output.append((t1, curve[-1]))
            return
        left, right = split(curve, 0.5)
        middle = (t0 + t1) / 2
        visit(left, t0, middle, depth + 1)
        visit(right, middle, t1, depth + 1)

    visit(points, 0, 1, 0)
    return output


@dataclass
class Segment:
    points: tuple
    samples: list
    lengths: list
    length: float

    @classmethod
    def make(cls, points):
        samples = flatten(points)
        lengths = [0.0]
        for (_, a), (_, b) in zip(samples, samples[1:]):
            lengths.append(lengths[-1] + math.dist(a, b))
        return cls(tuple(points), samples, lengths, lengths[-1])

    def parameter(self, distance):
        distance = max(0, min(self.length, distance))
        for i in range(1, len(self.samples)):
            if self.lengths[i] >= distance:
                span = self.lengths[i] - self.lengths[i - 1]
                fraction = (distance - self.lengths[i - 1]) / span if span else 0
                return self.samples[i - 1][0] + fraction * (
                    self.samples[i][0] - self.samples[i - 1][0])
        return 1.0

    def distance(self, parameter):
        """Arc length from the start to `parameter` (inverse of `parameter`)."""
        for i in range(1, len(self.samples)):
            if self.samples[i][0] >= parameter:
                span = self.samples[i][0] - self.samples[i - 1][0]
                fraction = (parameter - self.samples[i - 1][0]) / span if span else 0
                return self.lengths[i - 1] + fraction * (self.lengths[i] - self.lengths[i - 1])
        return self.length


def derivative(points, t):
    """Direction of travel of a line or cubic at parameter t (unnormalized)."""
    if len(points) == 2:
        return sub(points[1], points[0])
    p0, p1, p2, p3 = points
    a, b, c = sub(p1, p0), sub(p2, p1), sub(p3, p2)
    u = 1 - t
    return (u * u * a[0] + 2 * u * t * b[0] + t * t * c[0],
            u * u * a[1] + 2 * u * t * b[1] + t * t * c[1])


class Contour:
    def __init__(self, path):
        self.path = path
        self.indices = [i for i, node in enumerate(path.nodes) if node.type != OFFCURVE]
        self.nodes = [path.nodes[i] for i in self.indices]
        self.segments = []
        if not path.closed:
            raise GeometryError("Open outlines need stroke expansion before rounding")
        if len(self.indices) < 2:
            raise GeometryError("Closed contour has fewer than two on-curve points")
        count = len(path.nodes)
        for i, start in enumerate(self.indices):
            end = self.indices[(i + 1) % len(self.indices)]
            off = []
            cursor = (start + 1) % count
            while cursor != end:
                off.append(point(path.nodes[cursor]))
                cursor = (cursor + 1) % count
            endpoint = path.nodes[end]
            if endpoint.type == LINE and not off:
                pts = (point(path.nodes[start]), point(endpoint))
            elif endpoint.type == CURVE and len(off) == 2:
                pts = (point(path.nodes[start]), *off, point(endpoint))
            else:
                raise GeometryError(f"Unsupported segment {endpoint.type} with {len(off)} handles")
            self.segments.append(Segment.make(pts))

    def polygon(self):
        result = []
        for segment in self.segments:
            result.extend(p for _, p in segment.samples[:-1])
        return result


def winding(polygons, p):
    result = 0
    for polygon in polygons:
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            side = cross(sub(b, a), sub(p, a))
            if a[1] <= p[1] < b[1] and side > 0:
                result += 1
            elif b[1] <= p[1] < a[1] and side < 0:
                result -= 1
    return result


class InkGeometry(list):
    """Flattened edges for measurements, exact Béziers for ink containment."""

    def __init__(self):
        super().__init__()
        self.ink = pathops.Path()


def filled(polygons, p):
    if isinstance(polygons, InkGeometry):
        return polygons.ink.contains(p)
    return winding(polygons, p) != 0


def transform_polygon(polygon, matrix):
    xx, xy, yx, yy, dx, dy = matrix
    return [(xx * x + yx * y + dx, xy * x + yy * y + dy) for x, y in polygon]


class OutlineContext:
    """Immutable source geometry, including transformed component ink."""

    def __init__(self, font):
        self.font = font
        self.cache = {}

    def polygons(self, glyph, layer, stack=()):
        key = (glyph.name, layer.layerId)
        if key in self.cache:
            return self.cache[key]
        result = InkGeometry()
        for polygons, ink in self.members(glyph, layer, stack):
            result.ink.addPath(ink)
            result.extend(polygons)
        self.cache[key] = result
        return result

    def members(self, glyph, layer, stack=()):
        """(polygons, ink) of the layer's own paths, then of each component as placed."""
        if glyph.name in stack:
            raise GeometryError(f"Component cycle: {' -> '.join((*stack, glyph.name))}")
        own, ink = [], pathops.Path()
        # Ink as compiled: glyphsLib erases Glyphs open corners (the crossing
        # loops that cut a terminal or an arrow tip) at export, so a loop corner
        # is not exposed ink and must not be filleted into a visible blob.
        pen = EraseOpenCornersPen(ink.getPen())
        for path in layer.paths:
            contour = Contour(path)
            own.append(contour.polygon())
            pen.moveTo(contour.segments[0].points[0])
            for segment in contour.segments:
                if len(segment.points) == 2:
                    pen.lineTo(segment.points[-1])
                else:
                    pen.curveTo(*segment.points[1:])
            pen.closePath()
        result = [(own, ink)]
        for component in layer.components:
            base = self.font.glyphs[component.name]
            if base is None:
                raise GeometryError(f"Missing component {component.name} in {glyph.name}")
            base_layer = base.layers[layer.layerId] or base.layers[layer.associatedMasterId]
            if base_layer is None:
                raise GeometryError(f"Missing component layer {component.name}/{layer.layerId}")
            if component.smartComponentValues:
                raise GeometryError(f"Smart component {component.name} requires interpolation")
            base_geometry = self.polygons(base, base_layer, (*stack, glyph.name))
            ink = base_geometry.ink.transform(*component.transform)
            polygons = [transform_polygon(polygon, component.transform) for polygon in base_geometry]
            xx, xy, yx, yy = component.transform[:4]
            if xx * yy - xy * yx < 0:
                # A mirrored component runs backwards; compilers flip it back
                # when they decompose it, so its ink adds to the glyph's.
                ink.reverse()
                polygons = [polygon[::-1] for polygon in polygons]
            result.append((polygons, ink))
        return result


def scan_stems(polygons, y, upm):
    crossings = sorted(a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
                       for polygon in polygons
                       for a, b in zip(polygon, polygon[1:] + polygon[:1])
                       if (a[1] <= y < b[1]) or (b[1] <= y < a[1]))
    return [right - left for left, right in zip(crossings, crossings[1:])
            if upm * 0.008 < right - left < upm * 0.27
            and filled(polygons, ((left + right) / 2, y))]


def measure_stems(font, context, profile: Profile):
    """Use real vertical ink widths, not a single arbitrary family-wide radius."""
    measurements = {}
    for master in font.masters:
        samples = []
        for name in ("H", "I", "n", "h"):
            glyph = font.glyphs[name]
            if glyph is None or glyph.layers[master.id] is None:
                continue
            polygons = context.polygons(glyph, glyph.layers[master.id])
            height = master.capHeight if name.isupper() else master.xHeight
            for fraction in (0.2, 0.72, 0.82):
                samples.extend(scan_stems(polygons, height * fraction, font.upm))
        if not samples:
            raise GeometryError(f"Cannot measure vertical stems for {master.name}")
        measurements[master.id] = {
            "name": master.name, "weight": master.weightValue,
            "stem": median(samples), "samples": samples,
            "terminal_radius": median(samples) * profile.terminal,
            "acute_radius": median(samples) * profile.acute,
        }
    return measurements


@dataclass
class Corner:
    start: float
    end: float
    curve: tuple
    radius: float
    support: bool = False


@dataclass
class Proposal:
    """An exposed convex corner: its turn (radians) and ink thickness across it."""
    turn: float
    thickness: float = math.inf


def ink_side(polygons, position, direction, probe):
    normal = (-direction[1], direction[0])
    left = filled(polygons, add(position, normal, probe))
    right = filled(polygons, add(position, normal, -probe))
    return 1 if left and not right else -1 if right and not left else 0


def ink_depth(polygons, origin, direction):
    """Distance from `origin` along `direction` to the nearest outline crossing."""
    best = math.inf
    for polygon in polygons:
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            edge = sub(b, a)
            denominator = cross(direction, edge)
            if abs(denominator) < EPSILON:
                continue
            offset = sub(a, origin)
            distance = cross(offset, edge) / denominator
            fraction = cross(offset, direction) / denominator
            # The origin lies on the true curve; its own flattened edge sits
            # within the flattening tolerance and is not a crossing.
            if distance > FLATNESS * 6 and -1e-9 <= fraction <= 1 + 1e-9:
                best = min(best, distance)
    return best


def local_thickness(polygons, incoming, outgoing, side, stem):
    """Ink thickness across a convex corner: the thinner of its two edges,
    measured perpendicular from a point a little way along each edge."""
    result = math.inf
    for segment, at_end in ((incoming, True), (outgoing, False)):
        distance = min(stem * 0.25, segment.length * 0.25)
        t = segment.parameter(segment.length - distance if at_end else distance)
        position = evaluate(segment.points, t)
        direction = tangent(split(segment.points, t)[1])
        inward = (-direction[1] * side, direction[0] * side)
        result = min(result, ink_depth(polygons, position, inward))
    return result


def classify_corner(contour, index, polygons, stem, profile: Profile = SOFT):
    node = contour.nodes[index]
    if node.smooth:
        return "smooth", None
    incoming = contour.segments[index - 1]
    outgoing = contour.segments[index]
    if min(incoming.length, outgoing.length) < EPSILON:
        return "zero_length_construction_edge", None
    a, b = tangent(incoming.points, True), tangent(outgoing.points)
    turn = math.atan2(cross(a, b), dot(a, b))
    if abs(turn) < math.radians(7):
        return "tangent_or_nearly_straight", None
    if abs(turn) > math.radians(175):
        return "reversing_construction_corner", None
    probe = max(0.22, min(stem * 0.018, min(incoming.length, outgoing.length) * 0.08))
    distance = min(stem * 0.08, incoming.length * 0.3, outgoing.length * 0.3)
    before = evaluate(incoming.points, incoming.parameter(incoming.length - distance))
    after = evaluate(outgoing.points, outgoing.parameter(distance))
    side_in = ink_side(polygons, before, tangent(incoming.points, True), probe)
    side_out = ink_side(polygons, after, tangent(outgoing.points), probe)
    if not side_in or not side_out or side_in != side_out:
        return "hidden_or_overlapping_construction_corner", None
    if turn * side_in < 0:
        return "concave_ink_join_or_counter", None
    thickness = local_thickness(polygons, incoming, outgoing, side_in, stem) if profile.local else math.inf
    return "convex", Proposal(abs(turn), thickness)


def simple_polygon(points):
    edges = list(zip(points, points[1:] + points[:1]))
    return not any(proper_intersection(a, b, c, d)
                   for i, (a, b) in enumerate(edges) for j, (c, d) in enumerate(edges)
                   if j > i + 1 and not (i == 0 and j == len(edges) - 1))


def line_polygon(contour):
    """On-curve points of an all-line contour without zero-length edges, else None."""
    if any(len(segment.points) != 2 for segment in contour.segments):
        return None
    points = [segment.points[0] for segment in contour.segments if segment.length > EPSILON]
    return points if len(points) >= 3 else None


def signed_area(points):
    return sum(cross(a, b) for a, b in zip(points, points[1:] + points[:1])) / 2


def convex_line_polygon(contour, others):
    """Points of a simple convex all-line contour with no other contour inside, else None.

    A self-looping outline (L, N or M drawn as one polygon) has turns of one
    sign too, but its total turning is a multiple of 360°: it is not convex.
    """
    points = line_polygon(contour)
    if points is None:
        return None
    edges = [sub(q, p) for p, q in zip(points, points[1:] + points[:1])]
    turns = [math.atan2(cross(u, v), dot(u, v)) for u, v in zip(edges, edges[1:] + edges[:1])]
    if not (all(t >= -EPSILON for t in turns) or all(t <= EPSILON for t in turns)):
        return None
    if abs(abs(sum(turns)) - 2 * math.pi) > math.radians(1) or not simple_polygon(points):
        return None
    if any(polygon and winding([points], polygon[0]) for polygon in others):
        return None
    return points


def caliper_width(points):
    """Minimum caliper width of a convex polygon."""
    edges = [sub(q, p) for p, q in zip(points, points[1:] + points[:1])]
    return min(max(abs(cross(unit(edge), sub(point, origin))) for point in points)
               for origin, edge in zip(points, edges) if math.hypot(*edge) > EPSILON)


def stadium_radius(contour, others, stem, profile: Profile):
    """Under a round nib a simple convex straight contour without a hole (bar,
    slash, hyphen) is a stadium: radius half its width. Contours wider than
    2 × `profile.stadium` stems (arrowheads) and framed shapes (⌧, ∆) keep
    ordinary corners."""
    if not profile.stadium:
        return None
    points = convex_line_polygon(contour, others)
    if points is None:
        return None
    half = caliper_width(points) / 2
    return half if half <= profile.stadium * stem else None


def balanced_trim(line, point, direction, incoming):
    """Trim on a straight side that makes the fillet to `point` (heading in
    `direction` away from the corner) symmetric about its tangent crossing."""
    vertex = line.points[-1] if incoming else line.points[0]
    along = unit(sub(line.points[-1], line.points[0]))
    denominator = cross(along, direction)
    if abs(denominator) < EPSILON:
        return None
    offset = sub(point, vertex)
    # crossing = vertex + s·along = point - u·direction (incoming side), or
    # point + u·direction (outgoing side, `direction` then points into the corner)
    s = cross(offset, direction) / denominator
    u = cross(along, offset) / denominator * (1 if incoming else -1)
    if u <= EPSILON:
        return None
    trim = u - s if incoming else s + u
    return trim if 0 < trim < line.length else None


def make_corner(contour, index, radius, angle, limit_in, limit_out, t_in=None, t_out=None):
    """Circular fillet of `radius`, shrunk until both trims fit their limits.

    A given `t_in` or `t_out` fixes where the fillet meets that side (see
    `match_join_directions`); a straight other side then trims so the fillet
    stays symmetric about its tangent crossing, a curved one the same length.
    """
    incoming, outgoing = contour.segments[index - 1], contour.segments[index]
    trim = min(radius * math.tan(angle / 2), limit_in, limit_out)
    forced_in, forced_out = t_in is not None, t_out is not None
    if not forced_in:
        trim_in = trim
        if forced_out:
            trim_in = outgoing.distance(t_out)
            if len(incoming.points) == 2:
                q = evaluate(outgoing.points, t_out)
                trim_in = balanced_trim(incoming, q, unit(derivative(outgoing.points, t_out)), True) or trim_in
            trim_in = min(trim_in, limit_in)
        t_in = incoming.parameter(incoming.length - trim_in)
    if not forced_out:
        trim_out = trim
        if forced_in:
            trim_out = incoming.length - incoming.distance(t_in)
            if len(outgoing.points) == 2:
                p = evaluate(incoming.points, t_in)
                trim_out = balanced_trim(outgoing, p, unit(derivative(incoming.points, t_in)), False) or trim_out
            trim_out = min(trim_out, limit_out)
        t_out = outgoing.parameter(trim_out)
    radius = (incoming.length - incoming.distance(t_in) + outgoing.distance(t_out)) / 2 / math.tan(angle / 2)
    left = section(incoming.points, 0, t_in)
    right = section(outgoing.points, t_out, 1)
    p, q = left[-1], right[0]
    a, b = tangent(left, True), tangent(right)
    denominator = cross(a, b)
    if abs(denominator) < EPSILON:
        raise GeometryError("Fillet tangents do not intersect")
    distance_a = cross(sub(q, p), b) / denominator
    distance_b = cross(a, sub(q, p)) / denominator
    if min(distance_a, distance_b) <= EPSILON:
        raise GeometryError("Fillet tangent intersection is outside the corner")
    angle = math.acos(max(-1, min(1, dot(a, b))))
    alpha = (4 / 3) * math.tan(angle / 4) / math.tan(angle / 2)
    # These handles align exactly with the retained de Casteljau subcurves.
    curve = (p, add(p, a, alpha * distance_a), add(q, b, -alpha * distance_b), q)
    return Corner(t_in, t_out, curve, radius)


# A support fillet keeps topology where a corner is rounded only in other
# layers: long enough to survive integer coordinates, too small to see.
SUPPORT_TRIM = 2.0


def support_corner(contour, index):
    """A tiny non-degenerate fillet, tangent to both sides (nearly straight
    where the join is already smooth)."""
    incoming, outgoing = contour.segments[index - 1], contour.segments[index]
    trim = min(SUPPORT_TRIM, incoming.length * 0.25, outgoing.length * 0.25)
    if trim < 0.5:
        return None
    a, b = tangent(incoming.points, True), tangent(outgoing.points)
    angle = math.acos(max(-1, min(1, dot(a, b))))
    if angle > math.radians(1):
        try:
            corner = make_corner(contour, index, math.inf, angle, trim, trim)
            corner.support = True
            return corner
        except GeometryError:
            pass
    t_in, t_out = incoming.parameter(incoming.length - trim), outgoing.parameter(trim)
    left, right = section(incoming.points, 0, t_in), section(outgoing.points, t_out, 1)
    p, q = left[-1], right[0]
    third = math.dist(p, q) / 3
    return Corner(t_in, t_out, (p, add(p, tangent(left, True), third), add(q, tangent(right), -third), q),
                  0.0, support=True)


def proper_intersection(a, b, c, d):
    ab, cd = sub(b, a), sub(d, c)
    x, y = cross(ab, sub(c, a)), cross(ab, sub(d, a))
    z, w = cross(cd, sub(a, c)), cross(cd, sub(b, c))
    return x * y < -1e-12 and z * w < -1e-12


def safe_corner(corner, contour, index, polygons):
    curve = [p for _, p in flatten(corner.curve)]
    # Every point of the new boundary must remain in original ink. Check a
    # second dense parameter grid because a nearly flat cubic flattens sparsely.
    if not all(filled(polygons, evaluate(corner.curve, i / 24)) for i in range(1, 24)):
        return False
    for j, segment in enumerate(contour.segments):
        if j in (index - 1, index, (index - 1) % len(contour.segments)):
            continue
        line = [p for _, p in segment.samples]
        if any(proper_intersection(a, b, c, d)
               for a, b in zip(curve, curve[1:])
               for c, d in zip(line, line[1:])):
            return False
    return True


def planned_radius(proposal, turn, stem, profile: Profile, stadium=None):
    """Radius before trim limits: the profile at the corner's shared turn,
    capped by the apex recession at this layer's own turn (so no master's tip
    recedes past the limit, however much sharper it is than the mean) and by
    the local stroke, raised to a stadium's."""
    radius = stem * profile.factor(math.degrees(turn))
    weight = profile.acuteness(math.degrees(proposal.turn))
    if profile.recession and weight > 0:
        # A circle of radius r in a wedge of interior angle φ meets the
        # wedge's bisector r(1/sin(φ/2) - 1) short of the apex. The allowed
        # recession widens toward squarer corners, so the cap never steps.
        half = (math.pi - proposal.turn) / 2
        radius = min(radius, profile.recession * stem / weight / (1 / math.sin(half) - 1))
    if profile.local:
        radius = min(radius, profile.local * proposal.thickness)
    if stadium:
        radius = max(radius, stadium)
    return radius


def safe_fraction(contour, index, radius, angle, limits, polygons, upper):
    """Largest fraction (<= upper) of `radius` whose fillet stays in the ink."""
    def fits(fraction):
        try:
            return safe_corner(make_corner(contour, index, radius * fraction, angle, *limits),
                               contour, index, polygons)
        except GeometryError:
            return False

    if fits(upper):
        return upper
    low, high = 0.0, upper
    for _ in range(12):
        middle = (low + high) / 2
        low, high = (middle, high) if fits(middle) else (low, middle)
    return low


# Two fillets on one edge leave a flat of 4% of it. A flat that would land
# between half a unit and 3 units grows to 3: on the integer grid it would
# otherwise snap into a visible step, while a shorter one simply vanishes.
MIN_FLAT = 3.0


def trim_budget(segment):
    """The most two fillets may trim from one edge together."""
    flat = segment.length * 0.04
    if flat > 0.5:
        flat = max(flat, min(MIN_FLAT, segment.length * 0.5))
    return segment.length - flat


def edge_limits(contour, index, trims):
    """Trim limits on both edges of corner `index`. An edge rounded at both ends
    shares its trim budget in proportion to the trims wanted, so a short end
    between two unequal corners (italic stems, the r ear) gets one radius."""
    count = len(contour.nodes)
    limits = []
    for segment, other in ((contour.segments[index - 1], (index - 1) % count),
                           (contour.segments[index], (index + 1) % count)):
        wanted, neighbour, budget = trims[index], trims.get(other), trim_budget(segment)
        if neighbour is None or other == index:
            limits.append(budget / 2)
        elif wanted + neighbour > budget:
            limits.append(budget * wanted / (wanted + neighbour))
        else:
            limits.append(math.inf)
    return limits


def plan_corners(contours, geometries, stems, profile=SOFT, others=None):
    """Fillets for one path across compatible layers.

    `profile` is one Profile, or one per layer (the masters along a Roundness
    axis). Each corner gets one radius rule in every layer where it is
    exposed: its layer's profile at the corner's mean turn, at most
    `profile.local` of the stroke across the corner, then the largest fraction
    of that radius which stays inside the ink in all the layers sharing that
    profile. Two corners sharing an edge too short for both (a stroke end) get
    the smaller radius. Layers where the corner is not exposed, or whose
    profile is sharp, get a tiny support fillet so topology stays shared.
    Returns per-layer corner dicts, reason counters and exceptions.
    """
    count = len(contours[0].nodes)
    profiles = list(profile) if isinstance(profile, (list, tuple)) else [profile] * len(contours)
    others = others or [[] for _ in contours]
    reasons = [Counter() for _ in contours]
    exceptions = [[] for _ in contours]
    proposals = []
    for contour, polygons, stem, layer_profile, counter, errors in zip(
            contours, geometries, stems, profiles, reasons, exceptions):
        row = []
        for index in range(count):
            reason, proposal = classify_corner(contour, index, polygons, stem, layer_profile)
            counter[reason] += 1
            if proposal is None and reason in {"zero_length_construction_edge", "reversing_construction_corner",
                                               "hidden_or_overlapping_construction_corner"}:
                errors.append({"node": contour.indices[index], "reason": reason})
            row.append(proposal)
        proposals.append(row)
    # Layers sharing a profile share stadium status and radius fractions.
    rows = {}
    for k, layer_profile in enumerate(profiles):
        rows.setdefault(layer_profile, []).append(k)
    stadiums = [stadium_radius(contour, other, stem, layer_profile)
                for contour, other, stem, layer_profile in zip(contours, others, stems, profiles)]
    for members in rows.values():
        if not all(stadiums[k] for k in members):
            for k in members:
                stadiums[k] = None
    corners = [{} for _ in contours]
    turns, radii, trims = {}, [{} for _ in contours], [{} for _ in contours]
    for index in range(count):
        exposed = [k for k, row in enumerate(proposals) if row[index] is not None]
        if not exposed:
            continue
        turns[index] = sum(proposals[k][index].turn for k in exposed) / len(exposed)
        for k in exposed:
            if not profiles[k].sharp:
                radii[k][index] = planned_radius(proposals[k][index], turns[index], stems[k], profiles[k],
                                                 stadiums[k])
    for k, layer_radii in enumerate(radii):
        for index in sorted(layer_radii):
            following = (index + 1) % count
            if following == index or following not in layer_radii:
                continue
            wanted = sum(layer_radii[n] * math.tan(proposals[k][n].turn / 2) for n in (index, following))
            if wanted > trim_budget(contours[k].segments[index]):
                layer_radii[index] = layer_radii[following] = min(layer_radii[index], layer_radii[following])
        for index, radius in layer_radii.items():
            trims[k][index] = radius * math.tan(proposals[k][index].turn / 2)
    for index in turns:
        exposed = [k for k in range(len(contours)) if index in radii[k]]
        fractions = {}
        for k in exposed:
            fraction = fractions.get(profiles[k], 1.0)
            fraction = safe_fraction(contours[k], index, radii[k][index], proposals[k][index].turn,
                                     edge_limits(contours[k], index, trims[k]), geometries[k], fraction)
            if fraction <= 0:
                raise GeometryError(f"Cannot fillet node {contours[k].indices[index]}: "
                                    "new boundary leaves original ink or intersects another edge")
            fractions[profiles[k]] = fraction
        limits = {k: edge_limits(contours[k], index, trims[k]) for k in exposed}
        angles = {k: proposals[k][index].turn for k in exposed}
        built = {k: make_corner(contours[k], index, radii[k][index] * fractions[profiles[k]], angles[k],
                                *limits[k]) for k in exposed}
        if len(exposed) > 1:
            # A moved join keeps to its half of each edge and clear of what the
            # fillet at the edge's other end trims, moved (to its half) or not.
            rooms = {}
            for k in exposed:
                room = []
                for side, segment, other in ((0, contours[k].segments[index - 1], (index - 1) % count),
                                             (1, contours[k].segments[index], (index + 1) % count)):
                    used = 0.0
                    if other in trims[k] and other != index:
                        used = min(trims[k][other], edge_limits(contours[k], other, trims[k])[1 - side])
                    room.append(min(limits[k][side], trim_budget(segment) / 2, trim_budget(segment) - used))
                rooms[k] = tuple(room)
            matched = match_join_directions(contours, index, built, rooms, angles, geometries)
            if matched:
                built = matched
                reasons[exposed[0]]["matched_join_directions"] += 1
        for k in range(len(contours)):
            if k in exposed:
                corners[k][index] = built[k]
                if stadiums[k]:
                    reasons[k]["stadium"] += 1
                if fractions[profiles[k]] < 1:
                    exceptions[k].append({"node": contours[k].indices[index], "reason": "local_radius_reduction",
                                          "factor": round(fractions[profiles[k]], 4)})
            else:
                support = support_corner(contours[k], index)
                if support is not None:
                    corners[k][index] = support
                    reasons[k]["support_fillet"] += 1
    return corners, reasons, exceptions


def direction_parameter(segment, target, low, high):
    """Parameter in [low, high] where `segment` runs in direction `target`, or None."""
    def side(t):
        return cross(target, derivative(segment.points, t))

    a, b = side(low), side(high)
    if a * b > 0:
        return None
    for _ in range(48):
        middle = (low + high) / 2
        if side(middle) * a > 0:
            low = middle
        else:
            high = middle
    t = (low + high) / 2
    return t if dot(target, derivative(segment.points, t)) > 0 else None


def match_join_directions(contours, index, corners, rooms, angles, geometries):
    """Where a fillet meets a curve whose direction at the join differs between
    layers, move each layer's join along its curve to one shared direction.

    An interpolated smooth join stays smooth only if its handles keep one length
    ratio in every master, or one direction. Curved terminals (S, g, 3, ?)
    change their ratios so much between Thin and Black that no handle length
    can match them; a shared direction keeps the join smooth at every weight.
    The shared direction is the one nearest the layers' mean at which every
    layer's fillet still fits inside its ink, keeps at least half its radius
    and stays balanced (neither handle under a quarter of the other). Where
    no direction suits every layer, each layer takes the direction nearest the
    mean that suits it, which narrows the spread and so the kink. `rooms` holds
    each layer's longest trims (in, out). Returns new corners for every layer,
    or None.
    """
    layers = list(corners)
    sides = []
    for side, offset in (("t_in", -1), ("t_out", 0)):
        segments = {k: contours[k].segments[index + offset] for k in layers}
        if any(len(segment.points) != 4 for segment in segments.values()):
            continue
        directions = [unit(derivative(segments[k].points, getattr(corners[k], "start" if offset else "end")))
                      for k in layers]
        if all(abs(cross(directions[0], d)) < 1e-4 and dot(directions[0], d) > 0 for d in directions):
            continue
        mean = math.atan2(sum(d[1] for d in directions), sum(d[0] for d in directions))
        spread = [math.remainder(math.atan2(d[1], d[0]) - mean, math.tau) for d in directions]
        steps = range(math.floor(math.degrees(min(spread))), math.ceil(math.degrees(max(spread))) + 1)
        candidates = sorted((math.radians(step) for step in steps), key=abs)
        sides.append((offset, segments, [mean + c for c in candidates]))
    if not sides:
        return None

    def attempt(k, rank):
        forced = {}
        for offset, segments, targets in sides:
            target = targets[min(rank, len(targets) - 1)]
            segment = segments[k]
            reach = min(rooms[k][0 if offset else 1], trim_budget(segment))
            low, high = ((segment.parameter(segment.length - reach), 1 - 1e-6) if offset
                         else (1e-6, segment.parameter(reach)))
            t = direction_parameter(segment, (math.cos(target), math.sin(target)), low, high)
            if t is None:
                return None
            forced["t_in" if offset else "t_out"] = t
        try:
            corner = make_corner(contours[k], index, corners[k].radius, angles[k], *rooms[k], **forced)
        except GeometryError:
            return None
        handles = math.dist(corner.curve[0], corner.curve[1]), math.dist(corner.curve[2], corner.curve[3])
        if (corner.radius < 0.5 * corners[k].radius or min(handles) < 0.25 * max(handles)
                or not safe_corner(corner, contours[k], index, geometries[k])):
            return None
        return corner

    ranks = range(max(len(targets) for *_, targets in sides))
    tried = {}
    for rank in ranks:
        row = {}
        for k in layers:
            row[k] = tried[k, rank] = attempt(k, rank)
            if row[k] is None:
                break
        else:
            return row
    nearest = {}
    for k in layers:
        nearest[k] = next((corner for rank in ranks
                           for corner in [tried[k, rank] if (k, rank) in tried else attempt(k, rank)] if corner),
                          corners[k])
    return nearest if any(nearest[k] is not corners[k] for k in layers) else None


def prepare_corners(contour, polygons, stem, profile: Profile = SOFT):
    """`plan_corners` for a single layer."""
    corners, reasons, exceptions = plan_corners([contour], [polygons], [stem], profile)
    return corners[0], reasons[0], exceptions[0]


def write_contour(contour, selected, corners):
    """Same selected on-curve indices means the same topology in every master.

    A layer whose corner is rounded only elsewhere normally carries a tiny
    support fillet (`support_corner`); where even that cannot fit it receives a
    zero-length compatible cubic, not a moved point.
    Returns [(node index, handle index, opposite index)] for both ends of every
    selected fillet: the join node, the fillet handle beside it, and the point
    on the retained side that sets the join's tangent.
    """
    nodes, joins = [], []
    count = len(contour.nodes)
    for index, segment in enumerate(contour.segments):
        next_index = (index + 1) % count
        source = contour.nodes[next_index]
        start = corners[index].end if index in corners else 0
        end = corners[next_index].start if next_index in corners else 1
        retained = section(segment.points, start, end)
        for control in retained[1:-1]:
            nodes.append(GSNode(control, type=OFFCURVE))
        endpoint = copy.copy(source)
        endpoint._userData = copy.deepcopy(source._userData)
        endpoint.position = retained[-1]
        endpoint.type = CURVE if len(retained) == 4 else LINE
        if next_index in corners:
            endpoint.smooth = True
        nodes.append(endpoint)
        if next_index in selected:
            fillet = corners[next_index].curve if next_index in corners else (retained[-1],) * 4
            joins.append((len(nodes) - 1, len(nodes), len(nodes) - 2))
            nodes.extend(GSNode(p, type=OFFCURVE) for p in fillet[1:3])
            nodes.append(GSNode(fillet[-1], type=CURVE, smooth=True))
            joins.append((len(nodes) - 1, len(nodes) - 2, len(nodes)))
    # Keep the first original on-curve as the cyclic starting correspondence.
    # The emitted list starts after it, identically in every compatible layer.
    contour.path.nodes = nodes
    return joins


# Joins whose ratio would need a fillet handle changed by more than this factor
# keep their circular handles; the kink there is smaller than the distortion.
JOIN_RATIO_LIMIT = 1.6


def equalize_join_ratios(paths, joins):
    """Give every fillet join one handle-to-tangent ratio in all compatible layers.

    At a smooth join, the interpolated handle stays collinear with the retained
    side only if |fillet handle| / |opposite side| is the same in every master,
    or the tangent direction is. Where the direction changes across masters
    (curved terminals, diagonals), each fillet handle is rescaled along its own
    direction to the geometric mean ratio. Returns (equalized, kept) counts.
    """
    equalized = kept = 0
    count = len(paths[0].nodes)
    for node, handle, opposite in joins:
        rows = []
        for path in paths:
            p = point(path.nodes[node])
            h = point(path.nodes[handle % count])
            o = point(path.nodes[opposite % count])
            rows.append((p, sub(h, p), math.dist(o, p), sub(p, o)))
        if any(math.hypot(*arm) < 1e-6 or side < 1e-6 for _, arm, side, _ in rows):
            continue
        directions = [unit(direction) for *_, direction in rows]
        if all(abs(cross(directions[0], d)) < 1e-3 and dot(directions[0], d) > 0 for d in directions):
            continue
        ratios = [math.hypot(*arm) / side for _, arm, side, _ in rows]
        target = math.exp(sum(map(math.log, ratios)) / len(ratios))
        if max(target / r for r in ratios) > JOIN_RATIO_LIMIT or min(target / r for r in ratios) < 1 / JOIN_RATIO_LIMIT:
            kept += 1
            continue
        for path, (p, arm, side, _) in zip(paths, rows):
            path.nodes[handle % count].position = add(p, unit(arm), target * side)
        equalized += 1
    return equalized, kept


def design_layers(glyph, font):
    master_ids = {master.id for master in font.masters}
    return [layer for layer in glyph.layers
            if layer.layerId in master_ids or layer._is_bracket_layer() or layer._is_brace_layer()]


def layer_stem(layer, masters):
    """Interpolate the measured master stems for intermediate source layers."""
    if layer._is_brace_layer():
        weight = layer._brace_coordinates()[0]
        ordered = sorted(masters.values(), key=lambda item: item["weight"])
        if weight <= ordered[0]["weight"]:
            return ordered[0]["stem"]
        for left, right in zip(ordered, ordered[1:]):
            if weight <= right["weight"]:
                t = (weight - left["weight"]) / (right["weight"] - left["weight"])
                return left["stem"] + t * (right["stem"] - left["stem"])
        return ordered[-1]["stem"]
    key = layer.associatedMasterId or layer.layerId
    if key not in masters:
        raise GeometryError(f"Layer {layer.layerId} has no known master")
    return masters[key]["stem"]


def rename_metadata(font, family: Family):
    old_family = font.familyName
    font.familyName = family.name
    font.versionMajor, font.versionMinor = FONT_VERSION
    name_keys = {"familyName", "postscriptFontName", "postscriptFullName", "fileName",
                 "variableFontFamilyName", "variableFontName", "variableFileName",
                 "preferredFamilyName", "Name Table Entry"}
    property_keys = {"familyNames", "preferredFamilyNames", "postscriptFontName",
                     "postscriptFullName", "uniqueID", "versionString", "fullNames",
                     "variableFontFamilyName", "variableFontName"}
    is_italic = bool(font.masters) and all(
        "italic" in master.name.lower() or abs(master.italicAngle) > EPSILON
        for master in font.masters)
    for owner in (font, *font.masters, *font.instances):
        for parameter in owner.customParameters:
            if parameter.name in name_keys and isinstance(parameter.value, str):
                parameter.value = parameter.value.replace(old_family, family.name).replace(
                    family.upstream_key, family.key)
                if parameter.name in {"fileName", "variableFileName"} and is_italic:
                    parameter.value = parameter.value.replace(f"{family.key}[", f"{family.key}-Italic[")
        for prop in getattr(owner, "properties", []):
            if prop.key in property_keys:
                if prop.key == "versionString":
                    prop.value = f"Version {FONT_VERSION_STRING}"
                elif isinstance(prop.value, str):
                    prop.value = prop.value.replace(old_family, family.name)
                if prop._localized_values:
                    for language, value in prop._localized_values.items():
                        if isinstance(value, str):
                            prop._localized_values[language] = (
                                f"Version {FONT_VERSION_STRING}" if prop.key == "versionString"
                                else value.replace(old_family, family.name))
    author_file = Path(__file__).resolve().parent.parent / "AUTHORS.txt"
    author_record = next((line.strip() for line in author_file.read_text(encoding="utf-8").splitlines()
                          if line.strip() and not line.lstrip().startswith("#")), "")
    author = author_record.partition("<")[0].strip()
    if not author:
        raise GeometryError("AUTHORS.txt must identify the Goeist author")
    font.properties["descriptions"] = (
        f"{family.name} by {author}, developed under {MANUFACTURER}. "
        f"Rounded derivative of Vercel {family.upstream_label}. "
        f"Original design: {font.designer}. Original publishers and contributors: {font.manufacturer}. "
        "Upstream: https://github.com/vercel/geist-font. "
        "Not affiliated with or endorsed by Vercel, Inc."
    )
    font.designer = author
    font.manufacturer = MANUFACTURER
    # glyphsLib's setters do not replace existing localized values.
    for prop in font.properties:
        if prop.key in {"designers", "manufacturers"} and prop._localized_values:
            for language in prop._localized_values:
                prop._localized_values[language] = author if prop.key == "designers" else MANUFACTURER
    font.designerURL = DESIGNER_URL
    font.manufacturerURL = MANUFACTURER_URL
    # Replace Geist's inherited "VRCL" so Goeist names Shadcn Labs as its vendor.
    font.properties["vendorID"] = VENDOR_ID
    # Preserve the exact inherited notice (including every localized value).
    notice = f"Copyright 2026 {author} ({family.name} modifications and rounded outlines)"
    copyrights = [prop for prop in font.properties if prop.key == "copyrights"]
    if not copyrights:
        font.copyright = notice
    for prop in copyrights:
        if prop._localized_values:
            for language, value in prop._localized_values.items():
                if notice not in value:
                    prop._localized_values[language] = f"{notice}; {value}"
        elif notice not in prop.value:
            prop.value = f"{notice}; {prop.value}" if prop.value else notice
    # The inherited license and feature labels remain unchanged.


def add_automatic_ligatures(font):
    """Add the `liga` feature Glyphs.app generates from exported `a_b.liga` names.

    Longest sequences come first so `->>` wins over `->`. Applied identically to
    the unrounded baseline and the rounded source.
    """
    if any(feature.name == "liga" for feature in font.features):
        raise GeometryError("Source already defines liga; automatic ligatures would duplicate it")
    exported = {glyph.name for glyph in font.glyphs if glyph.export}
    rules = []
    for name in sorted(exported):
        parts = name[:-len(".liga")].split("_") if name.endswith(".liga") else []
        if len(parts) > 1 and all(part in exported for part in parts):
            rules.append((parts, name))
    if not rules:
        raise GeometryError("No exported `a_b.liga` glyphs to build liga from")
    rules.sort(key=lambda rule: (-len(rule[0]), rule[1]))
    feature = GSFeature("liga", "\n".join(f"sub {' '.join(parts)} by {name};" for parts, name in rules))
    feature.automatic = True
    stylistic = next((i for i, item in enumerate(font.features) if item.name.startswith("ss")),
                     len(font.features))
    font.features.insert(stylistic, feature)
    return len(rules)


def exact_geometry(glyph, font, codepoints):
    """True for glyphs (or `.suffix` alternates of glyphs) encoded in `codepoints`."""
    if not codepoints:
        return False
    base = font.glyphs[glyph.name.split(".")[0]] or glyph
    return any(int(code, 16) in codepoints for code in base.unicodes or ())


INTERMEDIATE_WEIGHTS = (200, 300, 500, 600, 700, 800)


def _lerp_point(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def add_intermediate_layers(font, weights=INTERMEDIATE_WEIGHTS):
    """Add a brace layer at each weight, interpolated from the unrounded design.

    A fillet is not linear in weight: interpolating rounded Thin, Regular and
    Black masters bends the joins of curved terminals by up to 30° in between.
    Rounding each named weight from its own interpolated outline makes every
    static instance exact. Widths are rounded as the baseline rounds them and
    anchors stay fractional like the baseline's, so no metric moves. Every
    glyph gets the same layer id per weight, so components find their base's
    layer. Returns the number of layers added.
    """
    if not font.masters or len(font.masters[0].axes) != 1:
        return 0
    # Composites inherit anchors from their components at export. Make the
    # masters' inherited anchors explicit first, so each brace layer carries the
    # interpolation of the masters' anchors, exactly as the baseline instances
    # interpolate them, not anchors re-derived from rounded component offsets.
    propagate_all_anchors(font)
    positions = {master.id: master.axes[0] for master in font.masters}
    origin = font.customParameters["Variable Font Origin"]
    default = positions.get(origin, font.masters[0].axes[0])
    minimum, maximum = min(positions.values()), max(positions.values())

    def normalized(value):
        """fontTools' axis normalization, so mixes match the baseline's to the last bit."""
        if value < default:
            return (value - default) / (default - minimum)
        return (value - default) / (maximum - default) if value > default else 0.0

    added = 0
    for glyph in font.glyphs:
        stops = sorted(((layer._brace_coordinates()[0] if layer._is_brace_layer() else positions[layer.layerId],
                         layer) for layer in glyph.layers
                        if layer.layerId in positions or layer._is_brace_layer()), key=lambda item: item[0])
        if len(stops) < 2:
            continue
        for weight in weights:
            if any(abs(position - weight) < 1e-6 for position, _ in stops):
                continue
            pairs = [(a, b) for a, b in zip(stops, stops[1:]) if a[0] < weight < b[0]]
            if not pairs:
                continue
            (wa, low), (wb, high) = pairs[0]
            # The baseline instancer adds (other - default) * scalar to the
            # default master; mix the same way where the span starts there.
            if wb == default:
                base_index, scalar = 1, normalized(weight) / normalized(wa)
            elif wa == default:
                base_index, scalar = 0, normalized(weight) / normalized(wb)
            else:
                base_index, scalar = 0, (weight - wa) / (wb - wa)

            def mix(a, b):
                base, other = (a, b) if base_index == 0 else (b, a)
                return base + (other - base) * scalar

            def mix_point(p, q):
                return mix(p[0], q[0]), mix(p[1], q[1])

            if (len(low.paths) != len(high.paths) or len(low.components) != len(high.components)
                    or any(len(p.nodes) != len(q.nodes) for p, q in zip(low.paths, high.paths))):
                raise GeometryError(f"{glyph.name}: layers at {wa:g} and {wb:g} are not interpolation compatible")
            layer = GSLayer()
            layer.layerId = f"goeist-intermediate-{weight}"
            layer.associatedMasterId = low.layerId if low.layerId in positions else low.associatedMasterId
            layer.name = f"{{{weight}}}"
            layer.attributes["coordinates"] = [weight]
            # Integers, as the baseline rounds this weight's interpolated
            # advance: the brace layer must not move any metric.
            layer.width = otRound(mix(low.width, high.width))
            for p, q in zip(low.paths, high.paths):
                path = GSPath()
                path.closed = p.closed
                path.nodes = [GSNode(mix_point(point(m), point(n)), type=m.type, smooth=m.smooth)
                              for m, n in zip(p.nodes, q.nodes)]
                layer.shapes.append(path)
            for c, d in zip(low.components, high.components):
                component = GSComponent(c.name)
                component.transform = tuple(mix(x, y) for x, y in zip(c.transform, d.transform))
                layer.shapes.append(component)
            high_anchors = {anchor.name: anchor for anchor in high.anchors}
            for anchor in low.anchors:
                if anchor.name in high_anchors:
                    # Fractional, as the baseline interpolates them; rounded once
                    # when the font is compiled.
                    layer.anchors.append(GSAnchor(anchor.name, Point(*mix_point(
                        tuple(anchor.position)[:2], tuple(high_anchors[anchor.name].position)[:2]))))
            glyph.layers.append(layer)
            added += 1
    return added


def layer_groups(glyph, font):
    """Design layers grouped by shape signature: each group shares topology.

    Special alternate layers may have genuinely different topology. The masters
    must agree: no reordering can manufacture compatibility for an incompatible
    upstream design; that needs an explicit source correction.
    """
    groups = {}
    for layer in design_layers(glyph, font):
        signature = tuple(
            ("path", shape.closed, tuple(n.type for n in shape.nodes))
            if hasattr(shape, "nodes") else ("component", shape.name)
            for shape in layer.shapes)
        groups.setdefault(signature, []).append(layer)
    master_ids = {master.id for master in font.masters}
    if sum(any(layer.layerId in master_ids for layer in group) for group in groups.values()) > 1:
        raise GeometryError(f"{glyph.name}: original master shape topology is incompatible")
    return list(groups.values())


class CubicRecorder(BasePen):
    """Records outlines as moveTo/lineTo/curveTo/closePath; quadratics become cubics."""

    def __init__(self):
        super().__init__(None)
        self.value = []

    def _moveTo(self, point):
        self.value.append(("moveTo", (point,)))

    def _lineTo(self, point):
        self.value.append(("lineTo", (point,)))

    def _curveToOne(self, a, b, c):
        self.value.append(("curveTo", (a, b, c)))

    def _closePath(self):
        self.value.append(("closePath", ()))


def collinear(u, v, tolerance=0.02):
    """Same direction within `tolerance` radians."""
    lu, lv = math.hypot(*u), math.hypot(*v)
    return lu > 1e-9 and lv > 1e-9 and dot(u, v) > 0 and abs(cross(u, v)) < tolerance * lu * lv


def smooth_join(previous, position, following):
    return collinear(sub(position, previous), sub(following, position), 1e-3)


def clean_contour(items, tolerance=1.5):
    """Drop the sub-unit segments and split lines that skia leaves at crossings.

    `items` is one closed contour as segments (each a list of (point, type),
    ending on its on-curve point; each starts where the previous ends). A
    segment whose points all lie within `tolerance` of its start is removed,
    and consecutive collinear lines merge, so a corner cut into slivers becomes
    one corner again.
    """
    changed = True
    while changed and len(items) > 3:
        changed = False
        for index, item in enumerate(items):
            start = items[index - 1][-1][0]
            if all(math.dist(start, point) < tolerance for point, _ in item):
                end = item[-1][0]
                del items[index]
                # Keep the contour closed: the previous segment now ends here.
                previous = items[index - 1]
                previous[-1] = (end, previous[-1][1])
                if len(previous) == 3:
                    previous[1] = (add(previous[1][0], sub(end, start)), OFFCURVE)
                changed = True
                break
            following = items[(index + 1) % len(items)]
            if len(item) == 1 and len(following) == 1:
                a, b, c = start, item[0][0], following[0][0]
                if collinear(sub(b, a), sub(c, b), 1e-3):
                    del items[index]
                    changed = True
                    break
            # A stub of line continuing a curve's tangent joins that curve.
            if len(item) == 1 and math.dist(start, item[0][0]) < 4:
                end = item[0][0]
                handle = next((p for p, _ in following[:2] if math.dist(p, end) > 1e-6), None) \
                    if len(following) == 3 else None
                previous = items[index - 1]
                before = next((p for p, _ in reversed(previous[:2]) if math.dist(p, start) > 1e-6), None) \
                    if len(previous) == 3 else None
                if handle and collinear(sub(end, start), sub(handle, end)):
                    del items[index]
                    changed = True
                    break
                if before and collinear(sub(start, before), sub(end, start)):
                    previous[1] = (add(previous[1][0], sub(end, start)), OFFCURVE)
                    previous[2] = (end, previous[2][1])
                    del items[index]
                    changed = True
                    break
    return items


def union_contours(ink):
    """The nonzero union of a pathops path as cleaned contours of segments."""
    recording = CubicRecorder()
    pathops.simplify(ink, clockwise=False).draw(recording)
    contours = []
    for operator, points in recording.value:
        if operator == "moveTo":
            start, items = points[0], []
        elif operator == "lineTo":
            items.append([(points[0], LINE)])
        elif operator == "curveTo":
            items.append([(points[0], OFFCURVE), (points[1], OFFCURVE), (points[2], CURVE)])
        else:
            if not items or math.dist(items[-1][-1][0], start) > 1e-9:
                items.append([(start, LINE)])
            contours.append(clean_contour(items))
    return contours


def items_path(items):
    """A closed GSPath from segments; joins between collinear handles are smooth."""
    flat = [node for item in items for node in item]
    nodes = []
    for index, (position, kind) in enumerate(flat):
        before, after = flat[index - 1], flat[(index + 1) % len(flat)]
        smooth = (kind != OFFCURVE and OFFCURVE in (before[1], after[1])
                  and smooth_join(before[0], position, after[0]))
        nodes.append(GSNode(position, type=kind, smooth=smooth))
    path = GSPath()
    path.closed = True
    path.nodes = nodes
    return path


def overlapping_members(members):
    """Indices of a layer's `OutlineContext.members` that take part in an
    overlap: shapes whose filled areas intersect, and the layer's own paths
    where they overlap each other or a path crosses itself (Geist Mono's L and
    N, some arrows), so the outline a user sees is not the outline as drawn."""
    found = set()
    own_polygons, own_ink = members[0]
    evenodd = pathops.Path()
    evenodd.addPath(own_ink)
    evenodd.fillType = pathops.FillType.EVEN_ODD
    if (pathops.simplify(own_ink).area - pathops.simplify(evenodd).area > 0.5
            or any(not simple_polygon(polygon) for polygon in own_polygons)):
        found.add(0)
    filled_areas = [pathops.simplify(ink) for _, ink in members]
    for i, j in itertools.combinations(range(len(members)), 2):
        if pathops.op(filled_areas[i], filled_areas[j], pathops.PathOp.INTERSECTION).area > 0.5:
            found |= {i, j}
    return found


def align_unions(unions):
    """Reorder and restart every layer's union contours to match the first
    layer's, or None if their segment structure differs anywhere."""
    reference = unions[0]
    aligned = [reference]
    for other in unions[1:]:
        if len(other) != len(reference):
            return None
        used, ordered = set(), []
        for items in reference:
            kinds = [len(item) for item in items]
            best = None
            for j, candidate in enumerate(other):
                if j in used or len(candidate) != len(items):
                    continue
                candidate_kinds = [len(item) for item in candidate]
                for shift in range(len(candidate)):
                    if candidate_kinds[shift:] + candidate_kinds[:shift] != kinds:
                        continue
                    rotated = candidate[shift:] + candidate[:shift]
                    cost = sum(math.dist(a[-1][0], b[-1][0]) for a, b in zip(items, rotated))
                    if best is None or cost < best[0]:
                        best = (cost, j, rotated)
            if best is None:
                return None
            used.add(best[1])
            ordered.append(best[2])
        aligned.append(ordered)
    return aligned


def merge_overlaps(font, context, skip):
    """Replace overlapping shapes by their union wherever every layer of a group
    yields the same union structure, so exposure is judged on the merged ink.

    Hidden construction then disappears, and corners where one shape crosses
    or uncovers another (Cyrillic descenders, ogoneks, ™) become ordinary
    outline corners. Bases merge before the composites that place them, so a
    composite is decomposed only where its own components overlap; their
    anchors are made explicit first. Returns (merged, incompatible) glyph
    names; incompatible glyphs keep their shapes.
    """
    propagate_all_anchors(font)
    order, seen = [], set()

    def visit(glyph):
        if glyph.name in seen:
            return
        seen.add(glyph.name)
        for layer in glyph.layers:
            for component in layer.components:
                base = font.glyphs[component.name]
                if base is not None:
                    visit(base)
        order.append(glyph)

    for glyph in font.glyphs:
        visit(glyph)
    merged, incompatible = [], []
    for glyph in order:
        if skip(glyph):
            continue
        for group in layer_groups(glyph, font):
            members = [context.members(glyph, layer) for layer in group]
            # Merge the same shapes in every layer, so they still correspond.
            taking = set().union(*(overlapping_members(layer_members) for layer_members in members))
            if not taking:
                continue
            unions = []
            for layer_members in members:
                ink = pathops.Path()
                for index in sorted(taking):
                    ink.addPath(layer_members[index][1])
                unions.append(union_contours(ink))
            aligned = align_unions(unions)
            if aligned is None:
                incompatible.append(glyph.name)
                continue
            for layer, contours in zip(group, aligned):
                # Shapes outside the overlap (an accent over a merged base) stay as drawn.
                removed = (list(layer.paths) if 0 in taking else []) + [
                    component for index, component in enumerate(layer.components, 1) if index in taking]
                for shape in removed:
                    layer.shapes.remove(shape)
                for items in contours:
                    layer.shapes.append(items_path(items))
                context.cache.pop((glyph.name, layer.layerId), None)
            merged.append(glyph.name)
    return merged, incompatible


def invert(matrix):
    xx, xy, yx, yy, dx, dy = matrix
    determinant = xx * yy - xy * yx
    a, b, c, d = yy / determinant, -xy / determinant, -yx / determinant, xx / determinant
    return a, b, c, d, -(a * dx + c * dy), -(b * dx + d * dy)


class Neighbourhood:
    """Ink beside a glyph's shape in its own coordinates: the glyph's other
    shapes, and the other shapes of every composite that places it (the dot
    over idotless, the period under exclam), through nested composites."""

    def __init__(self, font, context):
        self.font, self.context = font, context
        self.users = {}
        for glyph in font.glyphs:
            for layer in glyph.layers:
                for component in layer.components:
                    self.users.setdefault(component.name, set()).add(glyph.name)

    def own(self, glyph, layer, path=None, component=None):
        geometry = self.context.polygons(glyph, layer)
        result = [polygon for index, polygon in enumerate(geometry[:len(layer.paths)]) if index != path]
        for index, shape in enumerate(layer.components):
            if index == component:
                continue
            base = self.font.glyphs[shape.name]
            base_layer = base.layers[layer.layerId] or base.layers[layer.associatedMasterId]
            result.extend(transform_polygon(polygon, shape.transform)
                          for polygon in self.context.polygons(base, base_layer))
        return result

    def placed(self, glyph, layer_id, depth=0, edges=False):
        result = []
        if depth > 4:
            return result
        for name in sorted(self.users.get(glyph.name, ())):
            composite = self.font.glyphs[name]
            layer = composite.layers[layer_id]
            if layer is None:
                continue
            for index, component in enumerate(layer.components):
                if component.name != glyph.name:
                    continue
                inverse = invert(component.transform)
                beside = self.own(composite, layer, component=index) + self.placed(composite, layer_id, depth + 1, edges)
                if edges:
                    beside += advance_edges(layer)
                result.extend(transform_polygon(polygon, inverse) for polygon in beside)
        return result

    def around(self, glyph, layer, path, edges=False):
        """With `edges`, the advance box's sides count as ink too: the space a
        glyph keeps from its neighbours, as placed alone and in composites."""
        return (self.own(glyph, layer, path=path) + self.placed(glyph, layer.layerId, edges=edges)
                + (advance_edges(layer) if edges else []))


def advance_edges(layer):
    """The left and right sides of a layer's advance box, as two-point polygons."""
    return [[(x, -10000.0), (x, 10000.0)] for x in (0.0, float(layer.width))]


# A dot may close at most half this share of its gap to other ink (the other
# half is left to the neighbour, which may be a growing dot too).
GAP_SHARE = 0.25


def dot_polygon(contour, others, stem):
    """Points of a near-square straight dot (period, tittle), else None."""
    points = convex_line_polygon(contour, others)
    if points is None or len(points) != 4:
        return None
    sides = [math.dist(a, b) for a, b in zip(points, points[1:] + points[:1])]
    edges = [sub(q, p) for p, q in zip(points, points[1:] + points[:1])]
    turns = [math.degrees(abs(math.atan2(cross(u, v), dot(u, v)))) for u, v in zip(edges, edges[1:] + edges[:1])]
    if max(sides) > 1.35 * min(sides) or any(abs(turn - 90) > 25 for turn in turns):
        return None
    return points if caliper_width(points) <= 3 * stem else None


def segment_distance(p, a, b):
    edge = sub(b, a)
    length = dot(edge, edge)
    t = max(0.0, min(1.0, dot(sub(p, a), edge) / length)) if length > EPSILON else 0.0
    return math.dist(p, add(a, edge, t))


def polygon_distance(points, polygons):
    """Least distance from any of `points` to any edge of `polygons`."""
    return min((segment_distance(p, a, b) for polygon in polygons
                for a, b in zip(polygon, polygon[1:] + polygon[:1]) for p in points), default=math.inf)


def polyline_distance(point, line):
    """Least distance from `point` to an open polyline."""
    return min((segment_distance(point, a, b) for a, b in zip(line, line[1:])), default=math.inf)


def arc_handle(angle):
    """Cubic handle length per unit radius for a circular arc of `angle` radians."""
    return 4 / 3 * math.tan(angle / 4)


def dot_points(points, center, radius, round_dot, orientation):
    """The 8-segment dot of `dot_path` as a flat list of points (off, off, on)."""
    count = len(points)
    junctions = []
    if round_dot:
        angles = [math.atan2(p[1] - center[1], p[0] - center[0]) for p in points]
        gaps = [abs(math.remainder(angles[(i + 1) % count] - angles[i], math.tau)) for i in range(count)]
        for i in range(count):
            before, after = angles[i] - orientation * gaps[i - 1] / 4, angles[i] + orientation * gaps[i] / 4
            junctions.append(tuple(add(center, (math.cos(a), math.sin(a)), radius) for a in (before, after)))
    else:
        for i in range(count):
            p, previous, following = points[i], points[i - 1], points[(i + 1) % count]
            junctions.append((add(p, unit(sub(previous, p)), SUPPORT_TRIM), add(p, unit(sub(following, p)), SUPPORT_TRIM)))
    result = []
    for i in range(count):
        (a, b), (next_a, _) = junctions[i], junctions[(i + 1) % count]
        if round_dot:
            for start, end in ((a, b), (b, next_a)):
                sweep = abs(math.remainder(math.atan2(end[1] - center[1], end[0] - center[0])
                                           - math.atan2(start[1] - center[1], start[0] - center[0]), math.tau))
                tangent_start = unit((-(start[1] - center[1]) * orientation, (start[0] - center[0]) * orientation))
                tangent_end = unit((-(end[1] - center[1]) * orientation, (end[0] - center[0]) * orientation))
                handle = arc_handle(sweep) * radius
                result += [add(start, tangent_start, handle), add(end, tangent_end, -handle), end]
        else:
            corner = points[i]
            u, v = unit(sub(corner, a)), unit(sub(b, corner))
            turn = math.acos(max(-1.0, min(1.0, dot(u, v))))
            handle = arc_handle(turn) / math.tan(turn / 2) * SUPPORT_TRIM
            result += [add(a, u, handle), add(b, v, -handle), b,
                       lerp(b, next_a, 1 / 3), lerp(b, next_a, 2 / 3), next_a]
    return result


def dot_path(path, points, center, radius, roundness, orientation):
    """Write a dot as 8 cubic segments: at each polygon corner a corner piece,
    between corners a side piece. Roundness 1 gives a circle of `radius`
    (corner and side pieces are arcs, joined at a quarter of the angle between
    corners); 0 gives the polygon with each corner rounded by SUPPORT_TRIM,
    sides straight; values between blend the two. One structure for all, so
    they interpolate."""
    square = dot_points(points, center, radius, False, orientation)
    circle = dot_points(points, center, radius, True, orientation)
    positions = [lerp(p, q, roundness) for p, q in zip(square, circle)]
    path.nodes = [GSNode(p, type=CURVE if index % 3 == 2 else OFFCURVE, smooth=index % 3 == 2)
                  for index, p in enumerate(positions)]


def overshoot(font, context, layer_id):
    """How far round letters overshoot the baseline in this layer (o, else O)."""
    for name in ("o", "O"):
        glyph = font.glyphs[name]
        layer = glyph.layers[layer_id] if glyph is not None else None
        if layer is not None:
            return max(0.0, -min(y for polygon in context.polygons(glyph, layer) for _, y in polygon))
    return 0.0


def round_dots(font, pristine, masters, skip, profile_of):
    """Reshape near-square dots by each layer's `profile_of(layer).dots`: 1
    makes a circle of the same area, since an inscribed circle keeps only π/4
    of a square and rounded dots looked light beside the stems; 0 keeps the
    square with support-sized corners (the sharp end of a Roundness axis).
    A circle grows past the square's sides no further than round letters
    overshoot, and closes at most half of GAP_SHARE of the dot's gap to any
    neighbouring ink as drawn or to the side of its advance box, alone and as
    placed in composites (the neighbour may be another growing dot, or the
    next glyph). Every round layer grows by the same share of its equal-area
    size. Returns the dots replaced."""
    context, before = OutlineContext(font), OutlineContext(pristine)
    original = Neighbourhood(pristine, before)
    replaced = 0
    for glyph in font.glyphs:
        if skip(glyph):
            continue
        for group in layer_groups(glyph, font):
            shapes_wanted = [profile_of(layer).dots for layer in group]
            if any(value is None for value in shapes_wanted):
                continue
            geometries = [context.polygons(glyph, layer) for layer in group]
            stems = [layer_stem(layer, masters) for layer in group]
            for path_index in range(len(group[0].paths)):
                contours = [Contour(layer.paths[path_index]) for layer in group]
                shapes = [dot_polygon(contour, geometry[:path_index] + geometry[path_index + 1:], stem)
                          for contour, geometry, stem in zip(contours, geometries, stems)]
                if not all(shapes):
                    continue
                rows, growth, fits = [], 1.0, True
                for layer, points, roundness, geometry in zip(group, shapes, shapes_wanted, geometries):
                    area = signed_area(points)
                    edges = list(zip(points, points[1:] + points[:1]))
                    center = (sum(cross(a, b) * (a[0] + b[0]) for a, b in edges) / (6 * area),
                              sum(cross(a, b) * (a[1] + b[1]) for a, b in edges) / (6 * area))
                    inner, equal = caliper_width(points) / 2, math.sqrt(abs(area) / math.pi)
                    # A square counter (a hole) is not a dot.
                    fits = fits and geometry.ink.contains(center)
                    if roundness:
                        allowed = inner + overshoot(pristine, before, layer.layerId)
                        clear = math.inf
                        pristine_glyph = pristine.glyphs[glyph.name]
                        for polygon in original.around(pristine_glyph, pristine_glyph.layers[layer.layerId],
                                                       path_index, edges=True):
                            gap = polygon_distance(points, [polygon])
                            room = polygon_distance([center], [polygon]) - (1 - GAP_SHARE / 2) * gap
                            allowed = min(allowed, room)
                            if len(polygon) > 2:  # ink, not a side of the advance box
                                clear = min(clear, room)
                        # Even the smallest circle would close too much of the gap to other ink:
                        # keep the square. An advance side only limits growth (an italic dot
                        # may already reach past it, into the sidebearing).
                        fits = fits and clear >= inner
                        if equal > inner:
                            growth = min(growth, max(0.0, (allowed - inner) / (equal - inner)))
                    rows.append((points, center, inner, equal, math.copysign(1, area), roundness))
                if not fits:
                    continue
                for layer, (points, center, inner, equal, orientation, roundness) in zip(group, rows):
                    dot_path(layer.paths[path_index], points, center, inner + growth * max(0.0, equal - inner),
                             roundness, orientation)
                replaced += 1
    return replaced


def copy_layer_content(source, target):
    """Copy what a design layer compiles into `target`: width, outlines,
    components, anchors and layer data. Glyph objects link back to their
    font, so whole layers are never deep-copied."""
    target.width = source.width
    for key in ("metricLeft", "metricRight", "metricWidth", "vertWidth", "vertOrigin"):
        setattr(target, key, getattr(source, key))
    target.userData = copy.deepcopy(dict(source.userData))
    for shape in source.shapes:
        if hasattr(shape, "nodes"):
            path = GSPath()
            path.closed = shape.closed
            path.nodes = [GSNode(point(node), type=node.type, smooth=node.smooth) for node in shape.nodes]
            target.shapes.append(path)
        else:
            component = GSComponent(shape.name)
            component.transform = tuple(shape.transform)
            component.anchor = shape.anchor
            component.alignment = shape.alignment
            target.shapes.append(component)
    for anchor in source.anchors:
        target.anchors.append(GSAnchor(anchor.name, Point(*tuple(anchor.position)[:2])))


def add_roundness_masters(font, family: Family, masters):
    """Give the font a Roundness (ROND) axis with a row of masters per
    `family.roundness` value: the existing masters (and brace layers) become
    the default row, every other row a copy of their outlines, kerning and
    metrics. `masters` (measured stems) gains the new master ids. Returns
    {master id: Profile}."""
    _, default, _ = family.rond_axis
    font.axes.append(GSAxis(name="Roundness", tag="ROND"))
    mappings = font.customParameters["Axis Mappings"]
    if mappings is not None:
        mappings["ROND"] = {str(value): value for value, _ in family.roundness}
        font.customParameters["Axis Mappings"] = mappings
    for instance in font.instances:
        instance.axes = list(instance.axes) + [default]
    originals = list(font.masters)
    profiles = {}
    for master in originals:
        master.axes = list(master.axes) + [default]
        location = master.customParameters["Axis Location"]
        if location is not None:
            master.customParameters["Axis Location"] = location + [{"Axis": "Roundness", "Location": default}]
        profiles[master.id] = family.profile
    braces = [(glyph, layer) for glyph in font.glyphs for layer in glyph.layers if layer._is_brace_layer()]
    for _, layer in braces:
        layer.attributes["coordinates"] = list(layer._brace_coordinates()) + [default]
    for value, profile in family.roundness:
        if value == default:
            continue
        for master in originals:
            copy_master = GSFontMaster()
            copy_master.id = f"{master.id}-ROND{value}"
            copy_master.name = f"{master.name} {profile.name.title()}"
            copy_master.axes = list(master.axes[:-1]) + [value]
            for parameter in master.customParameters:
                copy_master.customParameters[parameter.name] = copy.deepcopy(parameter.value)
            location = master.customParameters["Axis Location"]
            if location is not None:
                copy_master.customParameters["Axis Location"] = location[:-1] + [
                    {"Axis": "Roundness", "Location": value}]
            font.masters.append(copy_master)  # also gives every glyph an empty layer
            # Vertical metrics and their overshoots (alignment zones), stems.
            copy_master.metrics = [copy.copy(value) for value in master.metrics]
            for key in ("stems", "numbers", "weight", "width", "iconName"):
                setattr(copy_master, key, copy.copy(getattr(master, key)))
            if master.id in font.kerningLTR:
                font.kerningLTR[copy_master.id] = copy.deepcopy(font.kerningLTR[master.id])
            masters[copy_master.id] = dict(masters[master.id], name=copy_master.name)
            profiles[copy_master.id] = profile
            for glyph in font.glyphs:
                source = glyph.layers[master.id]
                if source is not None:
                    copy_layer_content(source, glyph.layers[copy_master.id])
            for glyph, layer in braces:
                if layer.associatedMasterId != master.id:
                    continue
                brace = GSLayer()
                brace.layerId = f"{layer.layerId}-ROND{value}"
                brace.associatedMasterId = copy_master.id
                brace.name = layer.name
                brace.attributes["coordinates"] = list(layer._brace_coordinates()[:-1]) + [value]
                copy_layer_content(layer, brace)
                glyph.layers.append(brace)
    return profiles


def round_font(original, family: Family = FAMILIES["Goeist"], intermediate_weights=False, roundness=False):
    """Return a deep-copied GSFont plus a machine-readable geometry audit.

    With `intermediate_weights`, every named weight between the masters is
    rounded from its own interpolated outline (`add_intermediate_layers`). That
    source is for static instances only: in a variable font the extra masters'
    advance deltas are rounded per region and can move advances by a unit.
    With `roundness`, the font gains the family's Roundness axis
    (`add_roundness_masters`), each row rounded with its own profile and every
    corner planned across all rows, so they interpolate.
    """
    profile = family.profile
    original = copy.deepcopy(original)
    intermediate = add_intermediate_layers(original) if intermediate_weights else 0
    context = OutlineContext(original)
    masters = measure_stems(original, context, profile)

    def skip(glyph):
        return exact_geometry(glyph, original, family.exact_geometry)

    merged, incompatible = merge_overlaps(original, context, skip)
    counts = Counter({"intermediate_layers": intermediate, "merged_overlap_glyphs": len(set(merged))})
    row_profiles = add_roundness_masters(original, family, masters) if roundness else {}

    def profile_of(layer):
        return row_profiles.get(layer.associatedMasterId or layer.layerId, profile)

    pristine = copy.deepcopy(original)
    counts["circular_dots"] = round_dots(original, pristine, masters, skip, profile_of)
    font = copy.deepcopy(original)
    context = OutlineContext(original)
    report = {
        "family": family.name, "version": FONT_VERSION_STRING, "upm": original.upm,
        "original_family": original.familyName,
        "original_version": f"{original.versionMajor}.{original.versionMinor:03d}",
        "algorithm": "exposed-convex-cubic-fillet-v3", "profile": profile.name,
        "roundness": {master_id: row.name for master_id, row in row_profiles.items()},
        "flatness": FLATNESS,
        "masters": masters, "glyphs": [], "counts": counts,
        "overlaps_kept": sorted(set(incompatible)),
        "exceptions": [],
        "coordinate_policy": "fractional source coordinates; no pre-cu2qu integer rounding",
    }
    for source_glyph, glyph in zip(original.glyphs, font.glyphs):
        item = {"name": glyph.name, "export": bool(glyph.export), "layers": [],
                "rounded_corners": 0, "compatible_support_cubics": 0}
        if skip(glyph):
            item["exact_geometry"] = True
            report["counts"]["exact_geometry_glyphs"] += 1
            report["glyphs"].append(item)
            continue
        for group in layer_groups(glyph, font):
            geometries = [context.polygons(source_glyph, source_glyph.layers[layer.layerId]) for layer in group]
            stems = [layer_stem(layer, masters) for layer in group]
            entries = [{"id": layer.layerId, "name": layer.name, "paths": len(layer.paths),
                        "width": layer.width, "rounded_corners": 0,
                        "nodes_before": sum(len(path.nodes) for path in layer.paths),
                        "components": len(layer.components), "anchors": len(layer.anchors),
                        "compatible_support_cubics": 0, "classifications": Counter()} for layer in group]
            for path_index in range(len(group[0].paths)):
                contours = [Contour(layer.paths[path_index]) for layer in group]
                others = [geometry[:path_index] + geometry[path_index + 1:] for geometry in geometries]
                try:
                    corners, reasons, exceptions = plan_corners(
                        contours, geometries, stems, [profile_of(layer) for layer in group], others)
                except GeometryError as error:
                    raise GeometryError(f"{glyph.name}/{group[0].name}/path {path_index}: {error}") from error
                selected = set().union(*corners)
                joins = []
                for contour, layer_corners, entry, counter, errors in zip(contours, corners, entries,
                                                                          reasons, exceptions):
                    if selected:
                        joins = write_contour(contour, selected, layer_corners)
                    active = sum(not corner.support for corner in layer_corners.values())
                    entry["rounded_corners"] += active
                    entry["compatible_support_cubics"] += len(selected) - active
                    entry["classifications"].update(counter)
                    report["exceptions"].extend({"glyph": glyph.name, "layer": entry["id"], "path": path_index,
                                                 **error} for error in errors)
                    if selected - layer_corners.keys():
                        report["exceptions"].append({"glyph": glyph.name, "layer": entry["id"],
                            "path": path_index, "reason": "zero_length_counterparts",
                            "nodes": [contour.indices[i] for i in sorted(selected - layer_corners.keys())]})
                if joins and len(group) > 1:
                    equalized, kept = equalize_join_ratios([contour.path for contour in contours], joins)
                    report["counts"]["interpolation_join_ratios"] += equalized
                    report["counts"]["interpolation_join_ratios_kept"] += kept
            for layer, entry in zip(group, entries):
                entry["nodes_after"] = sum(len(path.nodes) for path in layer.paths)
                item["layers"].append(entry)
                item["rounded_corners"] += entry["rounded_corners"]
                item["compatible_support_cubics"] += entry["compatible_support_cubics"]
                report["counts"].update(entry["classifications"])
                report["counts"]["rounded_corners"] += entry["rounded_corners"]
                report["counts"]["compatible_support_cubics"] += entry["compatible_support_cubics"]
                report["counts"]["design_layers"] += 1
                report["counts"]["paths"] += entry["paths"]
                report["counts"]["nodes_before"] += entry["nodes_before"]
                report["counts"]["nodes_after"] += entry["nodes_after"]
                report["counts"]["components"] += entry["components"]
                report["counts"]["anchors"] += entry["anchors"]
        report["glyphs"].append(item)
    rename_metadata(font, family)
    if family.automatic_ligatures:
        report["automatic_ligatures"] = add_automatic_ligatures(font)
    report["counts"]["glyphs"] = len(font.glyphs)
    report["counts"]["exported_glyphs"] = sum(bool(glyph.export) for glyph in font.glyphs)
    return font, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--family", default="Goeist", choices=sorted(FAMILIES))
    parser.add_argument("--intermediate-weights", action="store_true",
                        help="Round every named weight from its own outline (static-instance source)")
    parser.add_argument("--roundness", action="store_true",
                        help="Add the family's Roundness (ROND) axis (variable-font source)")
    args = parser.parse_args(argv)
    try:
        font, report = round_font(GSFont(args.source), FAMILIES[args.family], args.intermediate_weights,
                                  args.roundness)
    except GeometryError as error:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"status": "failed", "source": str(args.source),
                                          "error": str(error)}, indent=2) + "\n")
        parser.exit(1, f"Rounding failed: {error}\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    font.save(args.output)
    report.update(status="complete", source=str(args.source), output=str(args.output))
    args.report.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
