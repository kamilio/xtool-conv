"""Geometry regressions using only synthetic lines and curves."""

import math
import unittest
from unittest.mock import patch
from svgpathtools import CubicBezier

from xtool_checks import _check_repeated_cuts, _curve_intersections
from xtool_conv import vector_path


class GeometryTests(unittest.TestCase):
    def test_overlap_checker_allows_endpoints_and_crossings_but_rejects_retracing(self):
        def cuts(*paths):
            return [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': d, 'transform': [1,0,0,1,0,0]}))
                    for i, d in enumerate(paths)]
        _check_repeated_cuts(cuts('M0 0L10 0', 'M10 0L10 10', 'M5 -5L5 5'), 'Test')
        for paths in [('M0 0L10 0', 'M8 0L4 0'), ('M0 0L10 0L0 0',),
                      ('M0 0Q5 10 10 0', 'M0 0Q2.5 5 5 5Q7.5 5 10 0')]:
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                _check_repeated_cuts(cuts(*paths), 'Test')

    def test_short_subdivisions_accumulate_repeated_cut_length(self):
        for pieces in (1, 4, 64, 512):
            paths = ['M0 0L0.4 0', 'M0 0' + ''.join(f'L{.4*i/pieces:.15g} 0' for i in range(1, pieces+1))]
            cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                     'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate(paths)]
            with self.subTest(pieces=pieces), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                _check_repeated_cuts(cuts, 'Short repeated fragments')

    def test_endpoint_junction_is_invariant_under_exact_subdivision(self):
        from svgpathtools import Path as SvgPath, QuadraticBezier, Line

        for first, other in ((CubicBezier(20j, 9j, 5+0j, 15+0j), CubicBezier(20j, 9j, 3+0j, 15+0j)),
                             (QuadraticBezier(0j, 5+0j, 10+1j), Line(0j, 10+0j))):
            for t in (.001, .005, .01, .02, .05):
                for split_both in (False, True):
                    paths = [SvgPath(first.cropped(0, t), first.cropped(t, 1)).d(),
                             SvgPath(other.cropped(0, t), other.cropped(t, 1)).d() if split_both else SvgPath(other).d()]
                    cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                             'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate(paths)]
                    with self.subTest(first=first, t=t, split_both=split_both):
                        _check_repeated_cuts(cuts, 'Subdivided isolated junction')

    def test_exact_zero_primitives_do_not_change_junctions_or_hide_retraces(self):
        from svgpathtools import Path as SvgPath, QuadraticBezier, Line

        first = CubicBezier(20j, 9j, 5+0j, 15+0j)
        other = CubicBezier(20j, 9j, 3+0j, 15+0j)
        for kind, degree in ((Line, 1), (QuadraticBezier, 2), (CubicBezier, 3)):
            zero_start = kind(*([first.start]*(degree+1)))
            zero_middle = kind(*([first.point(.2)]*(degree+1)))
            zero_end = kind(*([first.end]*(degree+1)))
            variants = [SvgPath(zero_start, first), SvgPath(first, zero_end),
                        SvgPath(first.cropped(0, .2), zero_middle, first.cropped(.2, 1))]
            for changed in variants:
                for comparison, repeated in ((other, False), (first, True)):
                    cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path.d(),
                             'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate((changed, SvgPath(comparison)))]
                    with self.subTest(kind=kind, changed=changed, repeated=repeated):
                        if repeated:
                            with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                                _check_repeated_cuts(cuts, 'Repeated cut with exact no-op')
                        else:
                            _check_repeated_cuts(cuts, 'Junction with exact no-op')
            reverse = SvgPath(first, zero_end, first.reversed(), zero_start)
            native = vector_path({'type': 'PATH', 'dPath': reverse.d(), 'transform': [1, 0, 0, 1, 0, 0]})
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                _check_repeated_cuts([({'id': 'backtrack'}, native)], 'Backtrack with exact no-op')

    def test_stationary_endpoint_parameterization_preserves_junctions(self):
        lines = ['M0 0L10 0', 'M0 0Q0 0 10 0', 'M0 0C0 0 0 0 10 0']
        for line in lines:
            for other, repeated in [('M0 0Q5 0 10 1', False), *((path, True) for path in lines)]:
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                         'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate((line, other))]
                with self.subTest(line=line, other=other):
                    if repeated:
                        with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                            _check_repeated_cuts(cuts, 'Nonuniformly parameterized duplicate')
                    else:
                        _check_repeated_cuts(cuts, 'Stationary endpoint junction')

    def test_redundant_move_at_open_endpoint_preserves_junction_and_bounds(self):
        for line in ('M10 0L0 0', 'M10 0L.125 0L0 0', 'M10 0L.125 0M.125 0L0 0'):
            cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                     'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate((line, 'M10 1Q5 0 0 0'))]
            before = [(bytes(path.serialize()), tuple(path.getBounds())) for _, path in cuts]
            with self.subTest(line=line):
                _check_repeated_cuts(cuts, 'Redundant move junction')
                self.assertEqual([(bytes(path.serialize()), tuple(path.getBounds())) for _, path in cuts], before)
                self.assertEqual(tuple(cuts[0][1].getBounds()), (0, 0, 10, 0))

    def test_redundant_moves_preserve_gaps_closed_boundaries_and_retraces(self):
        from xtool_checks import _segments

        for geometry, count, repeated in (
                ('M0 0L10 0M10 0L20 0', 1, False),
                ('M0 0L10 0M11 0L20 0', 2, False),
                ('M0 0L10 0M10 0L0 0', 1, True),
                ('M0 0L10 0M9 0L4 0', 2, True),
                ('M0 0L10 0L10 10ZM0 0L10 0', 2, True)):
            native = vector_path({'type': 'PATH', 'dPath': geometry, 'transform': [1, 0, 0, 1, 0, 0]})
            contours = []
            _segments(native, contours)
            with self.subTest(geometry=geometry):
                self.assertEqual(len(contours), count)
                if repeated:
                    with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                        _check_repeated_cuts([({'id': 'outline'}, native)], 'Move boundary with retrace')
                else:
                    _check_repeated_cuts([({'id': 'outline'}, native)], 'Move boundary')
        # The contour continuation rule is scoped to one object.
        cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                 'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate(('M0 0L10 0', 'M10 0L0 0'))]
        with self.assertRaisesRegex(ValueError, 'overlapping cut'):
            _check_repeated_cuts(cuts, 'Different-object retrace')

    def test_shared_prefix_length_ignores_straight_curve_parameterization(self):
        lines = ['M0 0L20 0', 'M0 0Q0 0 20 0', 'M0 0C0 0 0 0 20 0']
        for line in lines:
            for prefix, repeated in (('Q.0234375 0 .046875 0', False), ('Q.0625 0 .125 0', True)):
                other = 'M0 0'+prefix+'Q1.25 .0009765625 2.5 .03125'
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                         'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate((line, other))]
                before = [bytes(path.serialize()) for _, path in cuts]
                with self.subTest(line=line, repeated=repeated):
                    if repeated:
                        with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                            _check_repeated_cuts(cuts, 'Long common prefix')
                    else:
                        _check_repeated_cuts(cuts, 'Short common prefix')
                    self.assertEqual([bytes(path.serialize()) for _, path in cuts], before)

    def test_collinear_nonmonotone_curves_retain_backtracking(self):
        for geometry in ('M0 0Q2 0 1 0', 'M0 0C3 0 -2 0 1 0'):
            native = vector_path({'type': 'PATH', 'dPath': geometry, 'transform': [1, 0, 0, 1, 0, 0]})
            with self.subTest(geometry=geometry), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                _check_repeated_cuts([({'id': 'nonmonotone'}, native)], 'Collinear backtrack')

    def test_closed_tangent_contours_have_one_contact(self):
        import skia

        for x, y in ((0, 0), (200, 250), (450, 500)):
            for reverse in (False, True):
                first, second = skia.Path(), skia.Path()
                first.addCircle(x, y, 10)
                second.addCircle(x+20, y, 10, skia.PathDirection.kCCW if reverse else skia.PathDirection.kCW)
                with self.subTest(x=x, y=y, reverse=reverse):
                    _check_repeated_cuts([({'id': 'a'}, first), ({'id': 'b'}, second)], 'Tangent closed contours')

    def test_shared_prefix_followed_by_divergence_is_still_a_retrace(self):
        from svgpathtools import Path as SvgPath, Line

        base = CubicBezier(0j, 4+8j, 12+9j, 20+1j)
        prefix = base.cropped(0, .3)
        for offset in (0, .0005j):
            for pieces in (1, 3, 11):
                other = SvgPath(*(prefix.cropped(i/pieces, (i+1)/pieces) for i in range(pieces)),
                                Line(prefix.end, prefix.end+5j)).translated(offset)
                paths = [SvgPath(base).d(), other.d()]
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                        'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate(paths)]
                with self.subTest(offset=offset, pieces=pieces), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                    _check_repeated_cuts(cuts, 'Shared prefix followed by divergence')

    def test_partial_internal_retrace_is_rejected_across_subdivision(self):
        from svgpathtools import Path as SvgPath, Line

        base = CubicBezier(0j, 4+8j, 12+9j, 20+1j)
        for pieces in (1, 3, 11):
            for transform in ([1, 0, 0, 1, 0, 0], [.8, .6, -.6, .8, 250, 450], [4, 0, 0, 4, 0, 0]):
                paths = []
                for curve in (base.cropped(0, .7), base.cropped(.3, 1)):
                    primitives = [Line(curve.start-5j, curve.start), curve, Line(curve.end, curve.end+5j)]
                    paths.append(SvgPath(*(part.cropped(i/pieces, (i+1)/pieces)
                                           for part in primitives for i in range(pieces))).d())
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                        'transform': transform})) for i, path in enumerate(paths)]
                with self.subTest(pieces=pieces, transform=transform), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                    _check_repeated_cuts(cuts, 'Partial internal retrace')

    def test_native_rounding_of_subdivided_junction_is_position_independent(self):
        from svgpathtools import Path as SvgPath, QuadraticBezier, Line

        for first, other in ((CubicBezier(20j, 9j, 5+0j, 15+0j), CubicBezier(20j, 9j, 3+0j, 15+0j)),
                             (QuadraticBezier(0j, 5+0j, 10+1j), Line(0j, 10+0j))):
            for translation in ((0, 0), (100, 200), (450, 500)):
                for reverse in (False, True):
                    paths = [SvgPath(curve.cropped(0, .001), curve.cropped(.001, 1)) for curve in (first, other)]
                    if reverse:
                        paths = [path.reversed() for path in paths]
                    cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path.d(),
                             'transform': [1, 0, 0, 1, *translation]})) for i, path in enumerate(paths)]
                    with self.subTest(first=first, translation=translation, reverse=reverse):
                        _check_repeated_cuts(cuts, 'Native rounded junction')

    def test_intersection_work_is_bounded_for_coincident_curves(self):
        from svgpathtools.bezier import halve_bezier

        curve = CubicBezier(0j, 4+8j, 12+9j, 20+1j)
        with patch('xtool_checks.halve_bezier', wraps=halve_bezier) as split:
            self.assertIsNone(_curve_intersections(curve, curve))
        self.assertLessEqual(split.call_count, 2048)

    def test_rotated_offset_prefix_terminates_with_rejection(self):
        from svgpathtools import Path as SvgPath, Line
        import skia

        base = CubicBezier(0j, 4+8j, 12+9j, 20+1j)
        prefix = base.cropped(0, .3)
        angle = math.radians(37)
        paths = [SvgPath(base), SvgPath(prefix, Line(prefix.end, prefix.end+5j))]
        cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path.d(),
                'transform': [math.cos(angle), math.sin(angle), -math.sin(angle), math.cos(angle), 57, 112+i*.0005]}))
                for i, path in enumerate(paths)]
        with self.assertRaisesRegex(ValueError, 'overlapping cut'):
            _check_repeated_cuts(cuts, 'Rotated offset prefix')
        combined = skia.Path(cuts[0][1])
        combined.addPath(cuts[1][1])
        with self.assertRaisesRegex(ValueError, 'overlapping cut'):
            _check_repeated_cuts([({'id': 'both'}, combined)], 'Within-object offset prefix')

    def test_overlap_error_identifies_same_named_objects_and_measured_location(self):
        cuts = [({'id': identity, 'name': 'Glove outline'}, vector_path({
            'type': 'PATH', 'dPath': geometry, 'transform': [1, 0, 0, 1, 0, 0]
        })) for identity, geometry in [('first-outline', 'M0 0L10 0'), ('second-outline', 'M8 0L4 0')]]
        with self.assertRaises(ValueError) as error:
            _check_repeated_cuts(cuts, "Canvas 'Double-sided'")
        message = str(error.exception)
        self.assertIn('id=first-outline', message)
        self.assertIn('id=second-outline', message)
        self.assertIn('at least 4.000000 mm accumulated overlap', message)
        self.assertIn('(4.000000, 0.000000) to (8.000000, 0.000000) mm', message)
        self.assertIn('limit 0.1 mm, tolerance 0.001 mm', message)
        cuts[0] = (cuts[0][0], vector_path({'type': 'PATH', 'dPath': 'M0 0L10 0L0 0', 'transform': [1, 0, 0, 1, 0, 0]}))
        with self.assertRaisesRegex(ValueError, r"within 'Glove outline' \(id=first-outline\)"):
            _check_repeated_cuts(cuts[:1], 'Test')

    def test_separated_endpoint_components_do_not_hide_an_interior_retrace(self):
        from svgpathtools import Path as SvgPath

        first = CubicBezier(20j, 9j, 5+0j, 15+0j)
        other = CubicBezier(20j, 9j, 3+0j, 15+0j)
        for repeated in (first, first.reversed(), first.cropped(.3, .7),
                         first.cropped(.3, .7).reversed(), first.translated(.0005j)):
            with self.subTest(repeated=repeated):
                paths = [SvgPath(first).d(), SvgPath(other).d() + ' ' + SvgPath(repeated).d()]
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                        'transform': [1, 0, 0, 1, -100, 200]})) for i, path in enumerate(paths)]
                with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                    _check_repeated_cuts(cuts, 'Endpoint joins with interior retrace')

    def test_ambiguous_endpoint_intersections_keep_conservative_overlap_detection(self):
        paths = ['M0 20C0 9 5 0 15 0', 'M0 20C0 9 3 0 15 0']
        cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': path,
                'transform': [1, 0, 0, 1, 0, 0]})) for i, path in enumerate(paths)]
        with patch('xtool_checks._curve_intersections', return_value=None):
            with self.assertRaisesRegex(ValueError, 'overlapping cut'):
                _check_repeated_cuts(cuts, 'Unproved endpoint separation')

    def test_curved_partial_reversed_offset_and_within_object_retraces_still_fail(self):
        from svgpathtools import Path as SvgPath

        curve = CubicBezier(0j, 4+8j, 12+9j, 20+1j)
        d = lambda c: SvgPath(c).d()
        cases = [(d(curve), d(curve)), (d(curve), d(curve.reversed())),
                 (d(curve), d(curve.cropped(.25, .75))),
                 (d(curve.cropped(0, .7)), d(curve.cropped(.3, 1))),
                 (d(curve), d(curve.translated(.0005j))),
                 (d(curve)+' '+d(curve.cropped(.25, .75).reversed()),),
                 ('M0 0C20 0 -10 0 10 0',),
                 ('M0 0L10 0', 'M0 .0005L10 .0005'),
                 ('M0 0L10 0', 'M0 0Q5 .001 10 0')]
        for paths in cases:
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, 'overlapping cut'):
                cuts = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': geometry,
                        'transform': [1, 0, 0, 1, 0, 0]})) for i, geometry in enumerate(paths)]
                _check_repeated_cuts(cuts, 'True retrace')
        tangent = [({'id': str(i)}, vector_path({'type': 'PATH', 'dPath': geometry,
                    'transform': [1, 0, 0, 1, 0, 0]}))
                   for i, geometry in enumerate(('M0 0L10 0', 'M0 0Q5 0 10 1'))]
        _check_repeated_cuts(tangent, 'Line and diverging curve endpoint')



if __name__ == "__main__":
    unittest.main()
