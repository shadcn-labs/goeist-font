"""Focused source-geometry regressions; run with unittest discovery."""
import copy
import dataclasses
import math
import sys
import tempfile
import unittest
from pathlib import Path

from glyphsLib import GSFont, load
from glyphsLib.types import Point
from glyphsLib.classes import (
    CURVE, LINE, OFFCURVE, GSAnchor, GSAxis, GSComponent, GSFeature, GSFontMaster,
    GSGlyph, GSInstance, GSLayer, GSNode, GSPath,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from families import FAMILIES, FONT_VERSION  # noqa: E402
from rounding import (  # noqa: E402
    Contour, GeometryError, OutlineContext, add_automatic_ligatures, add_intermediate_layers, classify_corner,
    cross, dot, equalize_join_ratios, evaluate, filled, plan_corners,
    point, prepare_corners, proper_intersection, round_font, section, signed_area, stadium_radius, sub,
    tangent, write_contour,
)


def polygon(points):
    path = GSPath()
    path.closed = True
    path.nodes = [GSNode(p, type=LINE) for p in points]
    return path


def rectangle(width=100, height=100, x=0, y=0, clockwise=False):
    points = [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
    return polygon(list(reversed(points)) if clockwise else points)


def round_path(path, stem=20, others=()):
    contour = Contour(path)
    font = GSFont()
    glyph = GSGlyph("fixture")
    layer = GSLayer()
    layer.layerId = "fixture"
    layer.shapes.extend((path, *others))
    glyph.layers.append(layer)
    font.glyphs.append(glyph)
    polygons = OutlineContext(font).polygons(glyph, layer)
    corners, reasons, exceptions = prepare_corners(contour, polygons, stem)
    write_contour(contour, set(corners), corners)
    return corners, reasons, exceptions


def source_font():
    font = GSFont()
    font.format_version = 3
    font.familyName = "Geist"
    font.versionMajor, font.versionMinor = 1, 900
    font.upm = 1000
    font.axes = [GSAxis(name="Weight", tag="wght")]
    for name, weight in (("Thin", 100), ("Regular", 400), ("Black", 900)):
        master = GSFontMaster()
        master.id = name
        master.name = name
        master.axes = [weight]
        master.capHeight = 710
        master.xHeight = 530
        font.masters.append(master)
    for name in ("H", "O", "acutecomb", "Aacute"):
        glyph = GSGlyph(name)
        glyph.export = name != "acutecomb"
        glyph.leftKerningGroup = "H"
        glyph.rightKerningGroup = "O"
        for master, width in zip(font.masters, (32, 84, 194)):
            layer = GSLayer()
            layer.layerId = master.id
            layer.associatedMasterId = master.id
            layer.width = 600
            layer.anchors.append(GSAnchor("top", Point(300, 710)))
            if name == "H":
                layer.paths.append(rectangle(width, 710))
            elif name == "O":
                layer.paths.append(rectangle(400, 710))
                layer.paths.append(rectangle(180, 400, 100, 150, clockwise=True))
            elif name == "acutecomb":
                layer.paths.append(polygon([(0, 0), (40, 0), (100, 120), (60, 120)]))
            else:
                layer.components.append(GSComponent("H"))
                layer.components.append(GSComponent("acutecomb", offset=(100, 750)))
            glyph.layers.append(layer)
        font.glyphs.append(glyph)
    feature = GSFeature("ss01", "sub H by O;")
    font.features.append(feature)
    instance = GSInstance()
    instance.name = "Regular"
    instance.customParameters["fileName"] = "Geist-Regular"
    font.instances.append(instance)
    font.kerning = {font.masters[0].id: {"H": {"O": -25}}}
    return font


class RoundedGeometryTests(unittest.TestCase):
    def test_square_has_real_cubic_arcs_and_tangent_joins(self):
        path = rectangle()
        corners, _, _ = round_path(path)
        self.assertEqual(len(corners), 4)
        self.assertEqual(sum(n.type == CURVE for n in path.nodes), 4)
        contour = Contour(path)
        for index, node in enumerate(contour.nodes):
            self.assertTrue(node.smooth)
            a = tangent(contour.segments[index - 1].points, True)
            b = tangent(contour.segments[index].points)
            self.assertAlmostEqual(cross(a, b), 0, places=10)
            self.assertGreater(dot(a, b), 0.999999)
        arc = corners[1].curve
        midpoint = evaluate(arc, 0.5)
        chord_midpoint = ((arc[0][0] + arc[-1][0]) / 2,
                          (arc[0][1] + arc[-1][1]) / 2)
        self.assertGreater(math.dist(midpoint, chord_midpoint), 1)
        rounded = [contour.polygon()]
        self.assertFalse(filled(rounded, (99, 1)))
        self.assertTrue(filled(rounded, (50, 50)))

    def test_thin_heavy_and_intermediate_have_identical_topology(self):
        font = source_font()
        brace = copy.deepcopy(font.glyphs["H"].layers["Black"])
        brace.layerId = "intermediate"
        brace.attributes["coordinates"] = [801]
        brace.name = "{801}"
        font.glyphs["H"].layers.append(brace)
        rounded, report = round_font(font)
        layers = rounded.glyphs["H"].layers
        signatures = [tuple(node.type for node in layer.paths[0].nodes) for layer in layers]
        self.assertTrue(all(signature == signatures[0] for signature in signatures))
        self.assertGreater(report["masters"]["Black"]["terminal_radius"],
                           report["masters"]["Thin"]["terminal_radius"] * 4)
        self.assertTrue(any(layer["id"] == "intermediate"
                            and layer["rounded_corners"] == 4
                            for glyph in report["glyphs"] if glyph["name"] == "H"
                            for layer in glyph["layers"]))
        # More ink is removed from a heavy terminal, without using UPM alone.
        thin_max = max(n.position.y for n in layers["Thin"].paths[0].nodes
                       if n.type == CURVE and n.position.y < 100)
        heavy_max = max(n.position.y for n in layers["Black"].paths[0].nodes
                        if n.type == CURVE and n.position.y < 200)
        self.assertGreater(heavy_max, thin_max * 4)

    def test_short_edges_remain_ordered_and_do_not_self_intersect(self):
        path = rectangle(2, 100)
        corners, _, _ = round_path(path, stem=40)
        self.assertEqual(len(corners), 4)
        contour = Contour(path)
        for segment in contour.segments:
            self.assertGreater(segment.length, 0)
        points = contour.polygon()
        edges = list(zip(points, points[1:] + points[:1]))
        for i, (a, b) in enumerate(edges):
            for j, (c, d) in enumerate(edges):
                if abs(i - j) > 1 and {i, j} != {0, len(edges) - 1}:
                    self.assertFalse(proper_intersection(a, b, c, d))
        self.assertTrue(filled([points], (1, 50)))

    def test_existing_curve_is_trimmed_without_losing_tangency(self):
        path = polygon([(0, 0), (100, 0)])
        path.nodes.extend([GSNode((100, 30), type=OFFCURVE),
                           GSNode((120, 80), type=OFFCURVE),
                           GSNode((100, 100), type=CURVE),
                           GSNode((0, 100), type=LINE)])
        original_curve = Contour(path).segments[1].points
        corners, _, _ = round_path(path, stem=20)
        self.assertIn(1, corners)
        trimmed_point = evaluate(original_curve, corners[1].end)
        self.assertLess(math.dist(trimmed_point, corners[1].curve[-1]), 1e-8)
        right = Contour(path)
        for index, node in enumerate(right.nodes):
            if node.smooth:
                self.assertAlmostEqual(cross(tangent(right.segments[index - 1].points, True),
                                             tangent(right.segments[index].points)), 0, places=8)

    def test_curved_terminal_keeps_a_real_fillet_inside_exact_ink(self):
        source = Path(__file__).resolve().parents[1] / "sources/Goeist/upstream/Geist.glyphspackage"
        font = GSFont(source)
        glyph = font.glyphs["C"]
        layer = glyph.layers[font.masters[0].id]
        contour = Contour(copy.deepcopy(layer.paths[0]))
        polygons = OutlineContext(font).polygons(glyph, layer)
        terminal = contour.indices.index(16)
        corners, _, _ = prepare_corners(contour, polygons, 32)
        self.assertIn(terminal, corners)
        self.assertGreater(corners[terminal].radius, 10)
        self.assertTrue(all(filled(polygons, evaluate(corners[terminal].curve, i / 24))
                            for i in range(1, 24)))

    def test_counter_widths_features_components_and_input_survive(self):
        font = source_font()
        original_counter = [point(n) for n in font.glyphs["O"].layers["Thin"].paths[1].nodes]
        rounded, report = round_font(font)
        self.assertEqual(rounded.familyName, "Goeist")
        self.assertEqual((rounded.versionMajor, rounded.versionMinor), FONT_VERSION)
        self.assertEqual(rounded.instances[0].customParameters["fileName"], "Goeist-Regular")
        self.assertEqual(rounded.features[0].code, font.features[0].code)
        self.assertEqual(rounded.kerning, font.kerning)
        self.assertEqual([point(n) for n in rounded.glyphs["O"].layers["Thin"].paths[1].nodes],
                         original_counter)
        for before, after in zip(font.glyphs, rounded.glyphs):
            self.assertEqual(before.export, after.export)
            self.assertEqual(before.leftKerningGroup, after.leftKerningGroup)
            self.assertEqual(before.rightKerningGroup, after.rightKerningGroup)
            for old_layer, new_layer in zip(before.layers, after.layers):
                self.assertEqual(old_layer.width, new_layer.width)
                self.assertEqual([(a.name, tuple(a.position)) for a in old_layer.anchors],
                                 [(a.name, tuple(a.position)) for a in new_layer.anchors])
                self.assertEqual([(c.name, c.transform) for c in old_layer.components],
                                 [(c.name, c.transform) for c in new_layer.components])
        self.assertEqual(font.familyName, "Geist")
        self.assertEqual(len(font.glyphs["H"].layers["Thin"].paths[0].nodes), 4)
        self.assertTrue(any(g["name"] == "acutecomb" and g["rounded_corners"] > 0
                            for g in report["glyphs"]))

    def test_hidden_overlap_corners_are_not_nicked(self):
        path = rectangle()
        overlap = rectangle(50, 120, x=80, y=-10)
        corners, reasons, exceptions = round_path(path, stem=20, others=[overlap])
        self.assertEqual(set(corners), {0, 3})
        self.assertEqual(reasons["hidden_or_overlapping_construction_corner"], 2)
        self.assertTrue(any(e["reason"] == "hidden_or_overlapping_construction_corner"
                            for e in exceptions))
        after = [Contour(path).polygon(), Contour(overlap).polygon()]
        self.assertTrue(filled(after, (99.9, 0.1)))

    def test_smooth_and_tangent_nodes_are_not_rounded(self):
        path = polygon([(0, 0), (50, 0), (100, 0), (100, 100), (0, 100)])
        path.nodes[3].smooth = True
        contour = Contour(path)
        polygons = [contour.polygon()]
        self.assertEqual(classify_corner(contour, 1, polygons, 20)[0],
                         "tangent_or_nearly_straight")
        self.assertEqual(classify_corner(contour, 3, polygons, 20)[0], "smooth")
        corners, _, _ = prepare_corners(contour, polygons, 20)
        self.assertNotIn(1, corners)
        self.assertNotIn(3, corners)

    def test_hidden_master_counterpart_keeps_corresponding_nodes(self):
        a, b = rectangle(), rectangle()
        first, second = Contour(a), Contour(b)
        decisions, _, _ = prepare_corners(first, [first.polygon()], 20)
        b.nodes[1].smooth = True
        other, _, _ = prepare_corners(second, [second.polygon()], 20)
        selected = set(decisions) | set(other)
        write_contour(first, selected, decisions)
        write_contour(second, selected, other)
        self.assertEqual([n.type for n in a.nodes], [n.type for n in b.nodes])
        self.assertTrue(any(point(node) == (100, 0) for node in b.nodes))

    def test_serialized_source_retains_fractional_geometry_and_features(self):
        rounded, _ = round_font(source_font())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Goeist.glyphs"
            rounded.save(path)
            with path.open(encoding="utf-8") as stream:
                reopened = load(stream)
        self.assertEqual(reopened.familyName, "Goeist")
        self.assertEqual(reopened.features[0].code, "sub H by O;")
        for before, after in zip(rounded.glyphs["H"].layers["Thin"].paths[0].nodes,
                                 reopened.glyphs["H"].layers["Thin"].paths[0].nodes):
            self.assertLess(math.dist(point(before), point(after)), 0.001)
        self.assertTrue(any(abs(n.position.x - round(n.position.x)) > 0.01
                            for n in reopened.glyphs["H"].layers["Thin"].paths[0].nodes))

    def test_italic_variable_name_does_not_collide_with_upright(self):
        font = source_font()
        for master in font.masters:
            master.name += " Italic"
        font.instances[0].customParameters["fileName"] = "Geist[wght]"
        rounded, _ = round_font(font)
        self.assertEqual(rounded.instances[0].customParameters["fileName"],
                         "Goeist-Italic[wght]")
        self.assertEqual(font.instances[0].customParameters["fileName"], "Geist[wght]")

    def test_radius_blends_with_turn_instead_of_stepping(self):
        profile = FAMILIES["Goeist"].profile
        self.assertAlmostEqual(profile.factor(90), profile.terminal)
        self.assertAlmostEqual(profile.factor(130), profile.acute)
        # A symmetric apex measured at 109.8° on one side and 110.2° on the
        # other used to get radii 2.4x apart.
        self.assertLess(abs(profile.factor(109.8) - profile.factor(110.2)), 0.01)

    def test_acute_apex_recedes_at_most_the_recession_cap(self):
        chevron = [(154, 400), (230, 400), (300, 150), (370, 400), (446, 400), (300, 0)]  # 40° apex
        for family in ("Goeist", "GoeistMono"):
            profile = FAMILIES[family].profile
            contour = Contour(polygon(chevron))
            corners, _, _ = prepare_corners(contour, [contour.polygon()], 40, profile)
            apex = corners[5].curve
            reach = min(evaluate(apex, i / 32)[1] for i in range(33))
            self.assertLessEqual(reach, profile.recession * 40 + 1e-6)
            self.assertGreater(reach, 1)

    def test_apex_recession_holds_in_each_master_not_only_at_the_mean_turn(self):
        sharp = [(154, 400), (230, 400), (300, 150), (370, 400), (446, 400), (300, 0)]  # 40° apex
        blunt = [(x, y * 0.35) for x, y in sharp]  # same points, a much wider apex
        profile = FAMILIES["Goeist"].profile
        layers = [Contour(polygon(sharp)), Contour(polygon(blunt))]
        corners, _, _ = plan_corners(layers, [[c.polygon()] for c in layers], [40, 40], profile)
        apex = corners[0][5].curve
        self.assertLessEqual(min(evaluate(apex, i / 32)[1] for i in range(33)), profile.recession * 40 + 1e-6)

    def test_self_looping_or_framed_contours_are_not_stadiums(self):
        mono = FAMILIES["GoeistMono"].profile
        # A star polygon turns one way at every corner but loops twice.
        star = [(100 + 90 * math.cos(math.pi / 2 + k * 4 * math.pi / 5),
                 100 + 90 * math.sin(math.pi / 2 + k * 4 * math.pi / 5)) for k in range(5)]
        self.assertIsNone(stadium_radius(Contour(polygon(star)), [], 86, mono))
        frame, window = rectangle(120, 120), rectangle(60, 60, 30, 30, clockwise=True)
        self.assertIsNone(stadium_radius(Contour(frame), [Contour(window).polygon()], 86, mono))
        self.assertAlmostEqual(stadium_radius(Contour(frame), [], 86, mono), 60)

    def test_one_radius_fraction_per_corner_across_layers(self):
        # The fillet at the origin would cut into a counter in the heavy
        # layer only; both layers must keep the same radius-to-stem ratio.
        profile = dataclasses.replace(FAMILIES["Goeist"].profile, local=None)
        light, heavy = Contour(rectangle()), Contour(rectangle())
        counter = Contour(rectangle(10, 10, 3, 3, clockwise=True))
        corners, _, exceptions = plan_corners(
            [light, heavy], [[light.polygon()], [heavy.polygon(), counter.polygon()]], [20, 40], profile)
        self.assertLess(corners[1][0].radius, 40 * 0.52 * 0.9)
        self.assertAlmostEqual(corners[0][0].radius / 20, corners[1][0].radius / 40, places=6)
        self.assertTrue(any(e["reason"] == "local_radius_reduction" for e in exceptions[0]))

    def test_slanted_stroke_end_gets_one_radius_at_both_corners(self):
        slant = 700 * math.tan(math.radians(12))
        contour = Contour(polygon([(0, 0), (80, 0), (80 + slant, 700), (slant, 700)]))
        corners, _, _ = prepare_corners(contour, [contour.polygon()], 80)
        self.assertAlmostEqual(corners[0].radius, corners[1].radius, places=6)

    def test_fillet_meets_a_turning_curve_in_one_direction_in_every_layer(self):
        # The curve leaving the corner turns at different rates in the two
        # layers, so natural joins would point different ways and kink when
        # interpolated; matched joins share one direction.
        def layer(handle, shoulder):
            path = polygon([(0, 0), (200, 0)])
            path.nodes.extend([GSNode((200, handle), type=OFFCURVE), GSNode(shoulder, type=OFFCURVE),
                               GSNode((100, 200), type=CURVE), GSNode((0, 200), type=LINE)])
            return Contour(path)
        layers = [layer(80, (150, 200)), layer(30, (195, 190))]
        corners, reasons, _ = plan_corners(layers, [[c.polygon()] for c in layers], [40, 80])
        directions = [tangent(section(c.segments[1].points, corners[k][1].end, 1)) for k, c in enumerate(layers)]
        self.assertAlmostEqual(cross(*directions), 0, places=4)
        self.assertEqual(reasons[0]["matched_join_directions"], 1)

    def test_corner_hidden_in_one_layer_gets_a_real_support_fillet(self):
        exposed, covered = Contour(rectangle()), Contour(rectangle())
        cover = Contour(rectangle(40, 40, 80, -20))
        corners, _, _ = plan_corners([exposed, covered], [[exposed.polygon()],
                                                          [covered.polygon(), cover.polygon()]], [20, 20])
        self.assertFalse(corners[0][1].support)
        self.assertTrue(corners[1][1].support)
        self.assertGreater(math.dist(corners[1][1].curve[0], corners[1][1].curve[-1]), 1)
        write_contour(exposed, set(corners[0]), corners[0])
        write_contour(covered, set(corners[0]), corners[1])
        self.assertEqual([n.type for n in exposed.path.nodes], [n.type for n in covered.path.nodes])
        self.assertTrue(all(segment.length > 0.5 for segment in Contour(covered.path).segments))

    def test_round_nib_stroke_end_is_circular_not_elliptical(self):
        contour = Contour(rectangle(width=40, height=400))
        corners, _, _ = prepare_corners(contour, [contour.polygon()], 40, FAMILIES["GoeistMono"].profile)
        corner = corners[0]  # bottom-left: short bottom edge limits the trim
        start, end = corner.curve[0], corner.curve[-1]
        self.assertAlmostEqual(math.dist(start, (0, 0)), math.dist(end, (0, 0)), places=6)
        # A semicircle short of the flat that keeps it off the integer grid.
        self.assertTrue(0.45 * 40 < corner.radius < 0.5 * 40)

    def test_round_nib_turns_dot_wider_than_stem_into_circle(self):
        def dot_radii(profile):
            contour = Contour(rectangle(width=80, height=80))
            corners, _, _ = prepare_corners(contour, [contour.polygon()], 32, profile)
            return {round(corner.radius, 6) for corner in corners.values()}

        self.assertEqual(dot_radii(FAMILIES["GoeistMono"].profile), {80 * 0.48})
        self.assertEqual(dot_radii(FAMILIES["Goeist"].profile), {round(32 * 0.52, 6)})

    def test_box_drawing_keeps_exact_cell_edge_geometry(self):
        font = source_font()
        glyph = GSGlyph("lightHorizontal")
        glyph.unicodes = ["2500"]
        for master in font.masters:
            layer = GSLayer()
            layer.layerId = layer.associatedMasterId = master.id
            layer.width = 600
            layer.paths.append(rectangle(600, 60, 0, 300))
            glyph.layers.append(layer)
        font.glyphs.append(glyph)
        mono = dataclasses.replace(FAMILIES["GoeistMono"], automatic_ligatures=False)
        rounded, report = round_font(font, mono)
        self.assertEqual([point(n) for n in rounded.glyphs["lightHorizontal"].layers["Regular"].paths[0].nodes],
                         [(0, 300), (600, 300), (600, 360), (0, 360)])
        self.assertEqual(report["counts"]["exact_geometry_glyphs"], 1)

    def test_automatic_ligatures_prefer_longest_exported_sequence(self):
        font = GSFont()
        for name, export in (("hyphen", True), ("greater", True), ("hyphen_greater.liga", True),
                             ("hyphen_greater_greater.liga", True), ("greater_greater.liga", False)):
            glyph = GSGlyph(name)
            glyph.export = export
            font.glyphs.append(glyph)
        font.features.append(GSFeature("ss01", "sub hyphen by greater;"))
        self.assertEqual(add_automatic_ligatures(font), 2)
        self.assertEqual([feature.name for feature in font.features], ["liga", "ss01"])
        self.assertEqual(font.features[0].code.splitlines(),
                         ["sub hyphen greater greater by hyphen_greater_greater.liga;",
                          "sub hyphen greater by hyphen_greater.liga;"])
        with self.assertRaisesRegex(GeometryError, "already defines liga"):
            add_automatic_ligatures(font)

    def test_named_weights_become_exact_intermediate_masters(self):
        font = source_font()
        # An existing sparse layer must be interpolated through, not across.
        h = font.glyphs["H"]
        brace = copy.deepcopy(h.layers["Black"])
        brace.layerId, brace.associatedMasterId = "brace801", "Black"
        brace.attributes["coordinates"] = [801]
        brace.paths[0].nodes = rectangle(150, 710).nodes
        h.layers.append(brace)
        self.assertEqual(add_intermediate_layers(font), 4 * 6)
        layers = {layer._brace_coordinates()[0]: layer for layer in h.layers if layer._is_brace_layer()}
        self.assertEqual(sorted(layers), [200, 300, 500, 600, 700, 800, 801])
        width = lambda layer: max(point(n)[0] for n in layer.paths[0].nodes)
        self.assertAlmostEqual(width(layers[300]), 32 + (84 - 32) * 2 / 3)
        self.assertAlmostEqual(width(layers[800]), 84 + (150 - 84) * 400 / 401)
        # One id per weight, so a composite's component finds its base's layer.
        self.assertTrue(all(any(l.layerId == "goeist-intermediate-700" for l in glyph.layers)
                            for glyph in font.glyphs))
        rounded, report = round_font(source_font(), intermediate_weights=True)
        self.assertEqual(report["counts"]["intermediate_layers"], 4 * 6)
        rounded_700 = next(l for l in rounded.glyphs["H"].layers if l.layerId == "goeist-intermediate-700")
        self.assertTrue(any(n.type == CURVE for n in rounded_700.paths[0].nodes))

    def test_open_corner_loop_is_not_ink_and_keeps_its_construction(self):
        # A Glyphs open corner: the top-right edges overshoot and cross, leaving
        # a loop glyphsLib erases at export. Its corners are not exposed ink, so
        # they stay straight and the export still recognises and erases them.
        path = polygon([(0, 0), (100, 0), (100, 120), (120, 100), (0, 100)])
        _, reasons, _ = round_path(path)
        self.assertEqual(reasons["hidden_or_overlapping_construction_corner"], 2)
        positions = {point(n) for n in path.nodes}
        self.assertIn((100, 120), positions)
        self.assertIn((120, 100), positions)

    def test_join_ratios_match_across_masters_where_tangents_turn(self):
        def layer(direction, arm, side):
            path = GSPath()
            path.closed = True
            p = (100, 100)
            o = (p[0] - direction[0] * side, p[1] - direction[1] * side)
            h = (p[0] + direction[0] * arm, p[1] + direction[1] * arm)
            path.nodes = [GSNode(o, type=OFFCURVE), GSNode(p, type=CURVE, smooth=True),
                          GSNode(h, type=OFFCURVE), GSNode((200, 200), type=OFFCURVE),
                          GSNode((300, 100), type=CURVE)]
            return path
        diagonal = (math.sqrt(0.5), math.sqrt(0.5))
        paths = [layer((1, 0), 10, 40), layer(diagonal, 24, 60)]
        self.assertEqual(equalize_join_ratios(paths, [(1, 2, 0)]), (1, 0))
        ratios = [math.dist(point(p.nodes[2]), point(p.nodes[1])) / math.dist(point(p.nodes[0]), point(p.nodes[1]))
                  for p in paths]
        self.assertAlmostEqual(ratios[0], ratios[1])
        self.assertAlmostEqual(cross(sub(point(paths[1].nodes[2]), point(paths[1].nodes[1])), diagonal), 0)
        # Parallel tangents interpolate without a kink whatever the ratio.
        same = [layer((1, 0), 10, 40), layer((1, 0), 24, 60)]
        self.assertEqual(equalize_join_ratios(same, [(1, 2, 0)]), (0, 0))

    def test_unsupported_outline_fails_explicitly(self):
        path = rectangle()
        path.closed = False
        with self.assertRaisesRegex(GeometryError, "Open outlines"):
            Contour(path)
        path.closed = True
        path.nodes[0].type = "qcurve"
        with self.assertRaisesRegex(GeometryError, "Unsupported segment"):
            Contour(path)


def glyph_with(font, name, shapes_per_master, width=600):
    glyph = GSGlyph(name)
    for master in font.masters:
        layer = GSLayer()
        layer.layerId = layer.associatedMasterId = master.id
        layer.width = width
        layer.shapes.extend(shapes_per_master(master.id))
        glyph.layers.append(layer)
    font.glyphs.append(glyph)
    return glyph


def outline_points(layer):
    return [p for path in layer.paths for p in Contour(path).polygon()]


class OpticalCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.font = source_font()
        dips = {"Thin": 10, "Regular": 12, "Black": 14}
        glyph_with(self.font, "o", lambda m: [polygon([(50, -dips[m]), (450, -dips[m]), (450, 530), (50, 530)])])

    def test_abutting_component_merges_without_exposed_corner(self):
        # Like Cyrillic En with descender: a component stem and an L-shaped
        # path whose top corner starts inside the stem's ink.
        widths = {"Thin": 32, "Regular": 84, "Black": 194}
        glyph_with(self.font, "Hdescender", lambda m: [
            GSComponent("H"),
            polygon([(widths[m] + 40, -150), (widths[m] + 40, 60), (widths[m] - 20, 60),
                     (widths[m] - 20, 0), (widths[m], 0), (widths[m], -150)])])
        rounded, report = round_font(self.font)
        self.assertIn("Hdescender", [g["name"] for g in report["glyphs"]])
        self.assertEqual(report["overlaps_kept"], [])
        for layer in rounded.glyphs["Hdescender"].layers:
            self.assertEqual(len(layer.components), 0)
            polygons = [Contour(path).polygon() for path in layer.paths]
            for path in layer.paths:
                contour = Contour(path)
                reasons = {classify_corner(contour, i, polygons, 20)[0] for i in range(len(contour.nodes))}
                self.assertNotIn("convex", reasons, layer.layerId)

    def test_square_dot_becomes_equal_area_circle_within_its_gap(self):
        glyph_with(self.font, "period", lambda m: [rectangle(90, 90, 50, 0)])
        rounded, report = round_font(self.font)
        self.assertEqual(report["counts"]["circular_dots"], 1)
        for layer in rounded.glyphs["period"].layers:
            contour = Contour(layer.paths[0])
            self.assertTrue(all(node.type == CURVE and node.smooth for node in contour.nodes))
            self.assertAlmostEqual(abs(signed_area(contour.polygon())), 90 * 90, delta=90 * 90 * 0.01)
        # In a colon whose dots sit 20 units apart, both circles grow into
        # the same gap: each may close half of GAP_SHARE.
        glyph_with(self.font, "colon", lambda m: [GSComponent("period"), GSComponent("period", offset=(0, 110))])
        rounded, _ = round_font(self.font)
        for layer in rounded.glyphs["period"].layers:
            ys = [y for _, y in outline_points(layer)]
            self.assertLessEqual(max(ys), 45 + (45 + 20) - (1 - 0.25 / 2) * 20 + 0.5)

    def test_accent_outside_the_overlap_stays_a_component(self):
        widths = {"Thin": 32, "Regular": 84, "Black": 194}
        glyph_with(self.font, "Hdescenderacute", lambda m: [
            GSComponent("H"),
            polygon([(widths[m] + 40, -150), (widths[m] + 40, 60), (widths[m] - 20, 60),
                     (widths[m] - 20, 0), (widths[m], 0), (widths[m], -150)]),
            GSComponent("acutecomb", offset=(100, 750))])
        rounded, report = round_font(self.font)
        self.assertEqual(report["overlaps_kept"], [])
        for layer in rounded.glyphs["Hdescenderacute"].layers:
            self.assertEqual([component.name for component in layer.components], ["acutecomb"])
            self.assertEqual(len(layer.paths), 1)

    def test_square_counter_is_not_made_round(self):
        glyph_with(self.font, "squarehole", lambda m: [rectangle(300, 300, 50, 0),
                                                       rectangle(80, 80, 160, 110, clockwise=True)])
        rounded, report = round_font(self.font)
        self.assertEqual(report["counts"]["circular_dots"], 0)
        for layer in rounded.glyphs["squarehole"].layers:
            counter = min(layer.paths, key=lambda path: abs(signed_area(Contour(path).polygon())))
            self.assertTrue(all(node.type == LINE for node in counter.nodes))

    def test_roundness_axis_rows_interpolate_from_sharp_to_round(self):
        glyph_with(self.font, "period", lambda m: [rectangle(90, 90, 50, 0)])
        rounded, report = round_font(self.font, roundness=True)
        rows = [value for value, _ in FAMILIES["Goeist"].roundness]
        self.assertEqual(sorted({master.axes[1] for master in rounded.masters}), rows)
        self.assertEqual(len(rounded.masters), 3 * len(rows))
        self.assertEqual([axis.axisTag for axis in rounded.axes], ["wght", "ROND"])
        for glyph in rounded.glyphs:
            layers = [layer for layer in glyph.layers if layer.associatedMasterId == layer.layerId]
            self.assertEqual(len(layers), len(rounded.masters), glyph.name)
            self.assertEqual(len({tuple(n.type for p in layer.paths for n in p.nodes) for layer in layers}), 1,
                             glyph.name)
            self.assertEqual(len({(layer.width, len(layer.components)) for layer in layers
                                  if layer.associatedMasterId.startswith("Regular")}), 1, glyph.name)

        def regular(value):
            master = next(m for m in rounded.masters if m.axes == [400, value])
            return master.id

        def corner_cut(glyph, value):
            # How far the H stem's bottom-left fillet trims the bottom edge.
            layer = rounded.glyphs[glyph].layers[regular(value)]
            return min(x for x, y in outline_points(layer) if abs(y) < 1e-6)

        self.assertLessEqual(corner_cut("H", 0), 2 + 1e-6)
        self.assertLess(corner_cut("H", 0), corner_cut("H", 25))
        self.assertLess(corner_cut("H", 25), corner_cut("H", 50))
        self.assertLessEqual(corner_cut("H", 50), corner_cut("H", 100) + 1e-6)
        square = Contour(rounded.glyphs["period"].layers[regular(0)].paths[0])
        circle = Contour(rounded.glyphs["period"].layers[regular(50)].paths[0])
        self.assertAlmostEqual(abs(signed_area(square.polygon())), 90 * 90, delta=10)
        self.assertAlmostEqual(abs(signed_area(circle.polygon())), 90 * 90, delta=90 * 90 * 0.01)
        self.assertEqual(report["roundness"][regular(0)], "sharp")


if __name__ == "__main__":
    unittest.main()
