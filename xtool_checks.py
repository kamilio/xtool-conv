"""Strict production checks for populated, processable xTool Studio canvases."""

from collections import Counter, defaultdict
from io import BytesIO
import json
import math
import re
from zipfile import ZipFile

import numpy as np
from shapely import STRtree, box
from shapely.geometry import LineString
import skia
from svgpathtools import CubicBezier, Line, QuadraticBezier
from svgpathtools.bezier import halve_bezier

from xtool_canvas import flip_jig_roles, load_canvas
from xtool_conv import bitmap_path, vector_path, visible, VECTOR_OPERATIONS
from xtool_project import validate_project


def _segments(path, contours=None):
    """Flatten cut curves within 0.0002 mm."""
    result = []
    contours = [] if contours is None else contours
    contour = None

    def append(points, curve, low=0, high=1, depth=0):
        start, end = points[0], points[-1]
        chord = end - start
        if depth == 0:
            # Use a distance-linear parameter for exactly straight, monotone
            # curves. Their original Bézier parameter may be quadratic/cubic.
            if len(points) > 2 and chord != 0:
                projections = [(point-start)*chord.conjugate() for point in points]
                if (all(value.imag == 0 for value in projections)
                        and all(a.real <= b.real for a, b in zip(projections, projections[1:]))):
                    points, curve = [start, end], Line(start, end)
            contour['curves'].append(curve)
        if len(points) == 2:
            flat = True
        elif abs(chord) < 1e-12:
            flat = max(abs(p-start) for p in points) < .0002
        else:
            flat = all(abs(((p-start)/chord).imag)*abs(chord) < .0002
                       and 0 <= ((p-start)/chord).real <= 1 for p in points[1:-1])
        if flat or depth == 20:
            if abs(chord) > 1e-8:
                result.append((start, end, curve, low, high))
            return
        levels = [points]
        while len(levels[-1]) > 1:
            levels.append([(a+b)/2 for a, b in zip(levels[-1], levels[-1][1:])])
        middle = (low+high)/2
        append([level[0] for level in levels], curve, low, middle, depth+1)
        append([level[-1] for level in reversed(levels)], curve, middle, high, depth+1)

    iterator = iter(path)
    for verb, points in iterator:
        if verb == skia.Path.kMove_Verb:
            point = complex(points[0].x(), points[0].y())
            if (contour is not None and not contour['closed'] and contour['curves']
                    and contour['curves'][-1].end == point):
                continue  # A zero-distance break continues this object's open contour.
            contour = {'curves': [], 'closed': False}
            contours.append(contour)
        elif verb == skia.Path.kClose_Verb:
            contour['closed'] = True
        if verb == skia.Path.kConic_Verb:
            quads = skia.Path.ConvertConicToQuads(*points, iterator.conicWeight(), 5)
            for index in range(0, len(quads)-2, 2):
                controls = [complex(p.x(), p.y()) for p in quads[index:index+3]]
                if all(point == controls[0] for point in controls[1:]):
                    continue
                curve = QuadraticBezier(*controls)
                append(controls, curve)
        elif verb in (skia.Path.kLine_Verb, skia.Path.kQuad_Verb, skia.Path.kCubic_Verb):
            controls = [complex(p.x(), p.y()) for p in points]
            if all(point == controls[0] for point in controls[1:]):
                continue
            curve = {2: Line, 3: QuadraticBezier, 4: CubicBezier}[len(controls)](*controls)
            append(controls, curve)
    return result


def _nearest_on_curve(curve, point):
    coefficients = curve.poly().coeffs.copy()
    coefficients[-1] -= point
    real, imaginary = np.poly1d(coefficients.real), np.poly1d(coefficients.imag)
    roots = np.roots((real*real+imaginary*imaginary).deriv())
    parameters = [0, 1, *(r.real for r in roots if abs(r.imag) < 1e-8 and 0 < r.real < 1)]
    return min((abs(curve.point(t)-point), t) for t in parameters)


def _shared_curve_interval(first, second, rounding):
    """Find a common interval without confusing primitive ends with path ends."""
    matches = []
    for t in (0, 1):
        distance, u = _nearest_on_curve(second, first.point(t))
        if distance <= rounding:
            matches.append((t, u))
        distance, u = _nearest_on_curve(first, second.point(t))
        if distance <= rounding:
            matches.append((u, t))
    if len(matches) >= 2:
        low, high = min(matches), max(matches)
        if high[0]-low[0] > 1e-12 and abs(high[1]-low[1]) > 1e-12:
            if all(abs(first.point(low[0]+(high[0]-low[0])*t)-second.point(low[1]+(high[1]-low[1])*t)) <= rounding
                   for t in (0, .25, .5, .75, 1)):
                return (low[0], high[0]), tuple(sorted((low[1], high[1])))
    return None


def _curve_intersections(first, second):
    """Bound intersection work; None means the junction remains ambiguous."""
    if isinstance(first, Line) or isinstance(second, Line):
        try:
            return first.intersect(second)
        except (AssertionError, ValueError, NotImplementedError):
            return None
    pending = [(first.bpoints(), second.bpoints(), 0, 1, 0, 1)]
    result = []
    for _ in range(2048):
        if not pending:
            return result
        a, b, low, high, other_low, other_high = pending.pop()
        ax = [point.real for point in a]
        ay = [point.imag for point in a]
        bx = [point.real for point in b]
        by = [point.imag for point in b]
        if max(ax) < min(bx) or max(bx) < min(ax) or max(ay) < min(by) or max(by) < min(ay):
            continue
        size = max(max(ax)-min(ax), max(ay)-min(ay))
        other_size = max(max(bx)-min(bx), max(by)-min(by))
        if max(size, other_size) <= 1e-7:
            result.append(((low+high)/2, (other_low+other_high)/2))
        elif size >= other_size:
            left, right = halve_bezier(a)
            middle = (low+high)/2
            pending.extend(((left, b, low, middle, other_low, other_high),
                            (right, b, middle, high, other_low, other_high)))
        else:
            left, right = halve_bezier(b)
            middle = (other_low+other_high)/2
            pending.extend(((a, left, low, high, other_low, middle),
                            (a, right, low, high, middle, other_high)))
    return None


def _contour_point(contour, parameter):
    curves = contour['curves']
    if not contour['closed'] and parameter == len(curves):
        return curves[-1].end
    index = math.floor(parameter)
    return curves[index % len(curves)].point(parameter-index)


def _near_contour(contour, point):
    candidates = contour['tree'].query(box(point.real-.001, point.imag-.001,
                                            point.real+.001, point.imag+.001))
    return any(_nearest_on_curve(contour['curves'][index], point)[0] <= .001 for index in candidates)


def _junction_neighborhood(contour, other, center):
    count = len(contour['curves'])
    values = contour['parameters']
    if contour['closed']:
        values = [t+offset for offset in (-count, 0, count) for t in values]
    values = sorted(set(values) | {center})
    position = values.index(center)
    low = high = position
    separated = False
    while low > 0 and center-values[low] < count:
        low -= 1
        if not _near_contour(other, _contour_point(contour, values[low])):
            separated = True
            break
    while high < len(values)-1 and values[high]-center < count:
        high += 1
        if not _near_contour(other, _contour_point(contour, values[high])):
            separated = True
            break
    return (values[low], values[high]), separated


def _junction_curves(contour, bounds):
    count = len(contour['curves'])
    for index in range(math.floor(bounds[0]), math.ceil(bounds[1])):
        low, high = max(0, bounds[0]-index), min(1, bounds[1]-index)
        if high-low > 1e-12:
            curve = contour['curves'][index % count]
            yield curve.cropped(low, high), (index+low, index+high)


def _endpoint_join_ranges(first, second, first_t, second_t):
    """Prove an isolated junction on connected contours, across curve boundaries.

    Move commands define topology. A nearby primitive boundary is not a path
    endpoint, and a closed contour wraps when finding its local neighborhood.
    """
    if first is second:
        return None, False, []
    ranges, separation = zip(*(_junction_neighborhood(a, b, center)
                             for a, b, center in ((first, second, first_t), (second, first, second_t))))
    if not all(separation):
        return ranges, False, []
    pieces = [list(_junction_curves(contour, bounds)) for contour, bounds in zip((first, second), ranges)]
    curves = [[curve for curve, _ in group] for group in pieces]
    blocked = []
    common = []
    contacts = []
    intersections_found = []
    # Skia stores float32 coordinates. Only actual open contour endpoints get
    # this rounding allowance, never arbitrary subdivision points.
    for index, (contour, other) in enumerate(((first, second), (second, first))):
        if contour['closed']:
            continue
        for parameter in (0, len(contour['curves'])):
            if not ranges[index][0] <= parameter <= ranges[index][1]:
                continue
            point = _contour_point(contour, parameter)
            rounding = max(1e-6, abs(float(np.spacing(np.float32(point.real)))),
                           abs(float(np.spacing(np.float32(point.imag)))))
            if any(_nearest_on_curve(curve, point)[0] <= rounding for curve in curves[1-index]):
                contacts.append(point)
    origin = contacts[0] if contacts else min(
        (_nearest_on_curve(other, point)[0], point.real, point.imag)
        for curve in curves[0] for point in (curve.start, curve.end) for other in curves[1])
    if not contacts:
        distance, x, y = origin
        origin = complex(x, y)
        if distance <= 1e-10:
            contacts.append(origin)
    nearest, curve = min((_nearest_on_curve(curve, origin), index) for index, curve in enumerate(curves[0]))
    for order in range(1, len(curves[0][curve].bpoints())):
        tangent = curves[0][curve].derivative(nearest[1], order)
        if tangent != 0:
            break
    else:
        return ranges, False, []
    direction = tangent/abs(tangent)
    aligned = [[type(curve)(*((p-origin)/direction for p in curve.bpoints())) for curve in group]
               for group in curves]
    boxes = []
    for group in aligned:
        bounds = [curve.bbox() for curve in group]
        boxes.append([box(x0, y0, x1, y1) for x0, x1, y0, y1 in bounds])
    for first_index, a in enumerate(aligned[0]):
        for second_index, b in enumerate(aligned[1]):
            if not boxes[0][first_index].intersects(boxes[1][second_index]):
                continue
            # Native rounding can make a common curve look microscopically
            # different. Keep counting the common interval, even when the
            # rest of the neighborhood is an isolated junction.
            points = curves[0][first_index].bpoints() + curves[1][second_index].bpoints()
            rounding = max(1e-6, *(abs(float(np.spacing(np.float32(value))))
                                   for point in points for value in (point.real, point.imag)))
            shared = _shared_curve_interval(a, b, rounding)
            if shared:
                blocked.append(tuple((base[0]+(base[1]-base[0])*low, base[0]+(base[1]-base[0])*high)
                                     for base, (low, high) in zip((pieces[0][first_index][1], pieces[1][second_index][1]), shared)))
                common.append((curves[0][first_index].cropped(*shared[0]),
                               curves[1][second_index].cropped(*shared[1]), rounding))
                continue
            intersections = _curve_intersections(a, b)
            if intersections is None:
                return ranges, False, []
            intersections_found.extend(origin+direction*a.point(t) for t, _ in intersections)
    # A rounded endpoint is a surrogate for an intersection, not an additional
    # intersection displaced along a shallow tangent.
    contacts = intersections_found or contacts
    if not contacts:
        return ranges, False, []
    # Rounded subdivision may produce a short common prefix. Its travel stays
    # counted above, while its two ends are the same connected junction.
    points = contacts + [point for a, _, _ in common for point in (a.start, a.end)]
    connected = {0}
    while True:
        previous = len(connected)
        for index, point in enumerate(points):
            if any(abs(point-points[other]) <= .001 for other in connected):
                connected.add(index)
        for a, b, rounding in common:
            inside = {index for index, point in enumerate(points)
                      if _nearest_on_curve(a, point)[0] <= rounding and _nearest_on_curve(b, point)[0] <= rounding}
            if connected & inside:
                connected.update(inside)
        if len(connected) == previous:
            break
    return ranges, all(index in connected for index in range(len(contacts))), blocked


def _check_repeated_cuts(cuts, label):
    segments = []
    contours = []
    curve_contours = {}
    for object_index, (_, path) in enumerate(cuts):
        path_contours = []
        segments.extend((a, b, object_index, curve, low, high)
                        for a, b, curve, low, high in _segments(path, path_contours))
        for contour in path_contours:
            for index, curve in enumerate(contour['curves']):
                curve_contours[id(curve)] = contour, index
        contours.extend(path_contours)
    if not segments:
        return
    lines = [LineString([(a.real, a.imag), (b.real, b.imag)]) for a, b, *_ in segments]
    tree = STRtree(lines)
    bounds = np.array([line.bounds for line in lines])
    candidates = tree.query(box(bounds[:, 0]-.001, bounds[:, 1]-.001,
                                bounds[:, 2]+.001, bounds[:, 3]+.001))
    overlaps = defaultdict(float)
    parameters = defaultdict(set)
    for _, _, _, curve, low, high in segments:
        parameters[id(curve)].update((low, high))
    for contour in contours:
        contour['parameters'] = sorted({index+t for index, curve in enumerate(contour['curves'])
                                        for t in parameters[id(curve)] | {0, .5, 1}})
        bounds = [curve.bbox() for curve in contour['curves']]
        contour['tree'] = STRtree([box(x0, y0, x1, y1) for x0, x1, y0, y1 in bounds])
    joins = defaultdict(list)
    for i, j in zip(*candidates):
        if i >= j:
            continue
        a, b, owner, curve, low, high = segments[i]
        c, d, other, other_curve, other_low, other_high = segments[j]
        length, other_length = abs(b-a), abs(d-c)
        direction, other_direction = (b-a)/length, (d-c)/other_length
        if abs((other_direction/direction).imag) > .02:
            continue
        c_local, d_local = (c-a)/direction, (d-a)/direction
        start, end = max(0, min(c_local.real, d_local.real)), min(length, max(c_local.real, d_local.real))
        if end-start <= 1e-12:
            continue
        # Distance to both lines at the overlapping interval, not just endpoints.
        if max(abs(((a+direction*t-c)/other_direction).imag) for t in (start, end)) > .001:
            continue
        contour, curve_index = curve_contours[id(curve)]
        other_contour, other_index = curve_contours[id(other_curve)]
        if contour is not other_contour:
            first_interval = [curve_index+low+(high-low)*t/length for t in (start, end)]
            second_interval = [other_index+other_low+(other_high-other_low)*min(1, max(0,
                               ((a+direction*t-c)/other_direction).real/other_length)) for t in (start, end)]
            if second_interval[0] == second_interval[1]:
                continue
            centers = [sum(interval)/2 for interval in (first_interval, second_interval)]
            key = id(contour), id(other_contour)
            matches = [(ranges, valid, blocked) for ranges, valid, blocked in joins[key]
                       if all(bounds[0] <= center <= bounds[1] for bounds, center in zip(ranges, centers))]
            if not matches:
                ranges, valid, blocked = _endpoint_join_ranges(contour, other_contour, *centers)
                joins[key].append((ranges, valid, blocked))
                matches = [(ranges, valid, blocked)]
            for ranges, valid, blocked in matches:
                if not valid or not all(bounds[0]-1e-12 <= min(interval) and max(interval) <= bounds[1]+1e-12
                                        for bounds, interval in zip(ranges, (first_interval, second_interval))):
                    continue
                repeated = []
                for common_ranges in blocked:
                    lower, upper = 0, 1
                    for bounds, (p, q) in zip(common_ranges, (first_interval, second_interval)):
                        fractions = sorted((bound-p)/(q-p) for bound in bounds)
                        lower, upper = max(lower, fractions[0]), min(upper, fractions[1])
                    if upper > lower:
                        repeated.append((start+(end-start)*lower, start+(end-start)*upper))
                merged = []
                for left, right in sorted(repeated):
                    if merged and left <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                    else:
                        merged.append((left, right))
                repeated_length = sum(right-left for left, right in merged)
                if merged:
                    start, end = merged[-1]
                break
            else:
                repeated_length = end-start
        else:
            repeated_length = end-start
        if repeated_length <= 1e-12:
            continue
        pair = tuple(sorted((owner, other)))
        overlaps[pair] += repeated_length
        if overlaps[pair] > .1:
            objects = [f"{cuts[index][0].get('name', '')!r} (id={cuts[index][0]['id']})" for index in pair]
            subject = f'within {objects[0]}' if owner == other else f'between {objects[0]} and {objects[1]}'
            first, last = a+direction*start, a+direction*end
            raise ValueError(
                f"{label}: repeated or overlapping cut geometry {subject}; "
                f"detected at least {overlaps[pair]:.6f} mm accumulated overlap "
                f"(limit 0.1 mm, tolerance 0.001 mm). Latest overlapping segment: "
                f"({first.real:.6f}, {first.imag:.6f}) to ({last.real:.6f}, {last.imag:.6f}) mm")


def _jig_roles(canvas, displays):
    arcs, outlines, inner_cuts = set(), set(), set()
    for role in flip_jig_roles(canvas, displays):
        if 'generatedOutlineId' in role:
            arcs.update(role['arcIds'])
            outlines.add(role['generatedOutlineId'])
            inner_cuts.update(role.get('innerCutIds', []))
    return arcs, outlines, inner_cuts


def _check_processing_ids(device, canvases):
    # Native Studio uses device-global binding and patch registries, even though
    # its archive stores patches beneath individual canvases and modes.
    binding_scopes, patch_definitions, patch_scopes, profile_scopes = {}, {}, defaultdict(set), defaultdict(set)
    conflicts = set()
    for processing in device['processing'].values():
        for mode in processing['modes'].values():
            for patch_id, patch in mode.get('patches', {}).items():
                if patch_definitions.setdefault(patch_id, patch) != patch:
                    conflicts.add(patch_id)
    for canvas_id, (canvas, displays) in canvases.items():
        display_ids = {display['id'] for display in displays}
        for mode_name, mode in device['processing'][canvas_id]['modes'].items():
            scope = (canvas_id, mode_name)
            for binding in mode['bindings']:
                if binding.get('shadowOf') or not display_ids.intersection(binding.get('displayIds', [])):
                    continue
                context = f"Canvas {canvas.get('title', canvas_id)!r}, mode {mode_name!r}, binding {binding['bindingId']!r}"
                previous = binding_scopes.setdefault(binding['bindingId'], scope)
                if previous != scope:
                    raise ValueError(f'{context}: active binding ID is shared across canvases or modes')
                profile_scopes[binding['baseProfileId']].add(scope)
                for patch_id in binding.get('patchIds', []):
                    if patch_id not in mode.get('patches', {}):
                        raise ValueError(f'{context}: missing active patch {patch_id!r}; Studio would silently fall back to the base profile')
                    if patch_id in conflicts:
                        raise ValueError(f'{context}: conflicting definitions of device-global patch {patch_id!r}')
                    patch_scopes[patch_id].add(scope)
                    profile_scopes[mode['patches'][patch_id]['profileId']].add(scope)
    for patch_id, scopes in patch_scopes.items():
        if len(scopes) > 1:
            raise ValueError(f'Active patch {patch_id!r} is shared across {len(scopes)} canvases/modes; '
                             'Studio can delete another canvas\'s settings when editing it. '
                             'Run xtool-project repair to separate these IDs while preserving settings')
    for profile_id, scopes in profile_scopes.items():
        if len(scopes) > 1:
            raise ValueError(f'Active profile {profile_id!r} is shared across {len(scopes)} canvases/modes; '
                             'Studio can merge their patches during later edits and lose settings. '
                             'Run xtool-project repair to separate these IDs while preserving settings')


def validate_processing_project(entries):
    """Require every canvas to render and every enabled object to process once.

    Cut overlaps are checked to 0.001 mm, rejecting more than 0.1 mm of shared
    travel. Isolated crossings and shared endpoints are allowed. Material repeats
    are reported rather than rejected because intentional multipass cuts are valid.
    """
    validate_project(entries)
    project = json.loads(entries['project.json'])
    device = json.loads(entries[f"devices/device-{project['activeDeviceId']}.json"])
    is_s1 = device.get('deviceCode') == 'MD2' or (device.get('deviceCode') is None and device.get('extId') == 'S1')
    profiles = json.loads(entries['profiles.json'])['profiles']
    canvases = {cid: load_canvas(entries, cid) for cid in project['modules']['canvases']}
    _check_processing_ids(device, canvases)
    data = BytesIO()
    with ZipFile(data, 'w') as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    report = {'project': project.get('projectName', ''), 'canvases': [], 'warnings': []}
    with ZipFile(data) as archive:
        for canvas_id, (canvas, displays) in canvases.items():
            label = f"Canvas {canvas.get('title', canvas_id)!r}"
            if not displays:
                raise ValueError(f'{label}: empty canvas')
            if canvas.get('hidden'):
                raise ValueError(f'{label}: canvas is hidden')
            processing = device['processing'][canvas_id]
            mode = processing['modes'][processing['activeMode']]
            effective_profiles = {**profiles, **mode.get('profiles', {})}
            display_ids = {display['id'] for display in displays}
            jig_arcs, jig_outlines, jig_inner_cuts = _jig_roles(canvas, displays)
            assignments = defaultdict(list)
            for binding in mode['bindings']:
                if binding.get('shadowOf') or not display_ids.intersection(binding.get('displayIds', [])):
                    continue
                context = f"{label}, binding {binding['bindingId']!r}"
                if binding['baseProfileId'] not in effective_profiles:
                    raise ValueError(f'{context}: missing active profile {binding["baseProfileId"]!r}')
                profile = effective_profiles[binding['baseProfileId']]
                values = {'processingType': profile['processingType'], **profile.get('values', {})}
                for patch_id in binding.get('patchIds', []):
                    patch = mode['patches'][patch_id]
                    values.update(patch.get('overrides', {}))
                for display_id in binding['displayIds']:
                    assignments[display_id].append(values)
            ignored = set(mode.get('ignoredDisplayIds', []))
            role_ids = jig_arcs | jig_outlines | jig_inner_cuts
            role_paths = {}
            for display in displays:
                if display['id'] not in role_ids:
                    continue
                try:
                    path = vector_path(display, archive)
                    bounds = path.computeTightBounds()
                    if path.isEmpty() or not path.isFinite() or max(bounds.width(), bounds.height()) <= 0:
                        raise ValueError('flip jig role has empty or nonfinite geometry')
                    verbs = [verb for verb, _ in path]
                    if display['id'] in jig_arcs:
                        if skia.Path.kClose_Verb in verbs or display.get('isClosePath'):
                            raise ValueError('jig extension must remain an open arc')
                    elif verbs.count(skia.Path.kMove_Verb) != verbs.count(skia.Path.kClose_Verb):
                        raise ValueError('jig outline and inner cuts must remain closed')
                    role_paths[display['id']] = path
                except (KeyError, ValueError, ZeroDivisionError) as error:
                    raise ValueError(f"{label}, object {display['id']!r}: {error}") from error
            enabled_role_ids = {display['id'] for display in displays
                                if display['id'] in role_ids and visible(display, canvas, ignored)}
            enabled = 0
            text_count = 0
            cuts = []
            cut_objects = []
            zero_power = []
            passes = Counter()
            bounds = None
            orders = {'engrave': [], 'cut': [], 'jig': [], 'outline': [], 'inner': []}
            for display in displays:
                if not visible(display, canvas, ignored):
                    continue
                context = f"{label}, object {display.get('name', display['id'])!r}"
                try:
                    layer = canvas.get('layerData', {}).get(display.get('layerTag'))
                    if layer is None:
                        raise ValueError(f"missing visible layer {display.get('layerTag')!r}")
                    if len(assignments[display['id']]) != 1:
                        raise ValueError('needs exactly one active processing binding')
                    values = assignments[display['id']][0]
                    operation = values['processingType']
                    for key in ('power', 'speed', 'repeat'):
                        if key not in values:
                            raise ValueError(f'missing required {key} processing value')
                        value = values[key]
                        try:
                            finite = type(value) in (int, float) and math.isfinite(value)
                        except OverflowError:
                            finite = False
                        if not finite:
                            raise ValueError(f'{key} must be a finite number, got {value!r}')
                    if not 0 <= values['power'] <= 100:
                        raise ValueError(f"power must be between 0 and 100, got {values['power']!r}")
                    if values['speed'] <= 0:
                        raise ValueError(f"speed must be greater than 0, got {values['speed']!r}")
                    if values['repeat'] < 1 or int(values['repeat']) != values['repeat']:
                        raise ValueError(f"repeat must be an integer of at least 1, got {values['repeat']!r}")
                    if is_s1 and values['speed'] * 60 < 1:
                        raise ValueError(f"speed {values['speed']!r} mm/s produces F0 after S1 feed truncation; speed * 60 must be at least 1")
                    if values['power'] == 0:
                        zero_power.append(display['id'])
                    for item in [display, *display.get('charJSONs', [])]:
                        transform = item.get('transform', [])
                        if not isinstance(transform, list) or len(transform) != 6 or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in transform):
                            raise ValueError('invalid or nonfinite transform')
                    if display['type'] == 'TEXT':
                        if (not display.get('charJSONs') or not display.get('fontData')
                                or not isinstance(display.get('style'), dict) or not display['style'].get('fontFamily')):
                            raise ValueError('native text is missing saved glyphs or font data')
                        text_count += 1
                    if display['type'] == 'BITMAP':
                        if operation != 'BITMAP_ENGRAVING':
                            raise ValueError(f'bitmap assigned {operation}')
                        path = bitmap_path(display, archive)
                    else:
                        if operation not in VECTOR_OPERATIONS:
                            raise ValueError(f'vector assigned {operation}')
                        path = role_paths.get(display['id'])
                        if path is None:
                            path = vector_path(display, archive)
                    rect = path.computeTightBounds()
                    coords = list(rect)
                    if path.isEmpty() or not path.isFinite() or not all(math.isfinite(v) for v in coords) or max(rect.width(), rect.height()) <= 0:
                        raise ValueError('empty or nonfinite renderable geometry')
                    if bounds is None:
                        bounds = coords
                    else:
                        bounds = [min(bounds[0], coords[0]), min(bounds[1], coords[1]), max(bounds[2], coords[2]), max(bounds[3], coords[3])]
                    enabled += 1
                    order = layer.get('order', 0)
                    if operation == 'VECTOR_CUTTING':
                        cuts.append((display, path))
                        repeat = values['repeat']
                        passes[repeat] += 1
                        verbs = [verb for verb, _ in path]
                        closed = verbs.count(skia.Path.kMove_Verb) == verbs.count(skia.Path.kClose_Verb)
                        cut_objects.append({'id': display['id'], 'name': display.get('name', ''), 'closed': closed,
                                            'repeat': repeat, 'power': values.get('power'), 'speed': values.get('speed')})
                        is_jig = display['id'] in jig_arcs or (
                            display['id'] not in jig_outlines | jig_inner_cuts
                            and re.search(r'(?:^| - )(?:\d+\s+)?Jig extensions?\b', display.get('name') or ''))
                        orders['jig' if is_jig else 'cut'].append(order)
                        if display['id'] in jig_outlines:
                            orders['outline'].append(order)
                        if display['id'] in jig_inner_cuts:
                            orders['inner'].append(order)
                        if is_jig and (skia.Path.kClose_Verb in verbs or display.get('isClosePath')):
                            raise ValueError('jig extension must remain an open arc')
                    else:
                        orders['engrave'].append(order)
                except (KeyError, ValueError, ZeroDivisionError) as error:
                    raise ValueError(f'{context}: {error}') from error
            if not enabled:
                raise ValueError(f'{label}: empty visible canvas')
            if not enabled_role_ids <= {display['id'] for display, _ in cuts}:
                raise ValueError(f'{label}: enabled flip jig outline, inner cuts and arcs must be assigned to Cut')
            if orders['jig'] or orders['outline'] or orders['inner']:
                planning = mode.get('data') or {}
                if planning.get('pathPlanning') != 'custom' or planning.get('isProcessByLayer') is not True:
                    raise ValueError(f'{label}: jig requires pathPlanning=custom and isProcessByLayer=true; native auto planning ignores layer order')
                if any(type(order) not in (int, float) or not math.isfinite(order)
                       for phase in orders.values() for order in phase):
                    raise ValueError(f'{label}: jig layer orders must be finite numbers')
                # Studio reverses ascending saved layer order into layer IDs,
                # which the native compiler executes ascending. Highest order
                # therefore runs first: engraving > holes > outlines > jig arcs.
                if orders['jig'] and orders['cut'] and max(orders['jig']) >= min(orders['cut']):
                    raise ValueError(f'{label}: jig extensions must cut after the original outlines')
                if orders['inner'] and orders['outline'] and min(orders['inner']) <= max(orders['outline']):
                    raise ValueError(f'{label}: inner cuts must run before the original outlines')
                if orders['engrave'] and min(orders['engrave']) <= max(orders['cut'] + orders['jig']):
                    raise ValueError(f'{label}: engraving must precede the original cuts')
            _check_repeated_cuts([(display, path) for display, path in cuts
                                  if assignments[display['id']][0]['power'] > 0], label)
            if any(repeat > 1 for repeat in passes):
                report['warnings'].append(f'{label}: cut repeats exceed one: {dict(passes)}')
            if zero_power:
                report['warnings'].append(f"{label}: power=0 objects remain enabled (S0 motion): {', '.join(zero_power)}")
            report['canvases'].append({'id': canvas_id, 'title': canvas.get('title', ''), 'displays': len(displays),
                'visible_displays': enabled, 'text_objects': text_count, 'cuts': len(cuts), 'bounds_mm': bounds,
                'cut_passes': dict(passes), 'cut_objects': cut_objects, 'zero_power_object_ids': zero_power})
    return report
