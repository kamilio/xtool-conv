"""Add a flip jig to one upright glove while retaining its single-sided canvas."""

from copy import deepcopy
import json
import hashlib
import math
from uuid import uuid4

import numpy as np
from scipy.optimize import minimize_scalar
from shapely import set_precision, union_all
from shapely.affinity import scale
from shapely.geometry import LineString, MultiPoint, Point, Polygon
from shapely.ops import linemerge
import skia
from svgpathtools import CubicBezier, Line, Path, parse_path

from xtool_conv import processing_operations, vector_path
from xtool_project import encode, refresh_cover
from xtool_canvas import clone_canvas, flip_jig_roles, load_canvas, write_canvas


SINGLE_SIDED = "Single-sided - original outline"
DOUBLE_SIDED = "Double-sided - flip jig"
JIG_COLOR = "#ff8000"


def _svg(path):
    commands = []
    iterator = iter(path)
    for verb, points in iterator:
        coords = lambda values: " ".join(f"{p.x():.9g},{p.y():.9g}" for p in values)
        if verb == skia.Path.kMove_Verb:
            commands.append("M" + coords(points))
        elif verb == skia.Path.kLine_Verb:
            commands.append("L" + coords(points[1:]))
        elif verb == skia.Path.kQuad_Verb:
            commands.append("Q" + coords(points[1:]))
        elif verb == skia.Path.kCubic_Verb:
            commands.append("C" + coords(points[1:]))
        elif verb == skia.Path.kConic_Verb:
            quads = skia.Path.ConvertConicToQuads(*points, iterator.conicWeight(), 3)
            for i in range(1, len(quads), 2):
                commands.append("Q" + coords(quads[i:i+2]))
        elif verb == skia.Path.kClose_Verb:
            commands.append("Z")
    return "".join(commands)


def _paths(path):
    return [part for part in parse_path(_svg(path)).continuous_subpaths() if part]


def _native(path):
    return vector_path({"type": "PATH", "dPath": path.d(), "transform": [1, 0, 0, 1, 0, 0]})


def _samples(path, step=.03):
    points = [(p.real, p.imag) for segment in path
              for p in (segment.point(t) for t in np.linspace(
                  0, 1, max(2, math.ceil(segment.length()/step)), endpoint=False))]
    points.append((path.end.real, path.end.imag))
    return points


def _polygon_jig(original, axis):
    # Old templates use thousands of short straight edges. A micron grid removes
    # numerical seams that would otherwise leave falsely connected cuff slivers.
    points = []
    for segment in original:
        points.extend([(segment.start.real, segment.start.imag)] if isinstance(segment, Line)
                      else _samples(Path(segment))[:-1])
    polygon = set_precision(Polygon(points), .001)
    if polygon.is_empty:
        raise ValueError("Glove outline collapses below 0.001 mm geometry precision")
    polygon_boundary = polygon.boundary
    axis = round(axis, 3)
    mirrored = set_precision(scale(polygon, xfact=-1, origin=(axis, 0)), .001)
    union = set_precision(polygon.union(mirrored), .001)
    if union.geom_type != "Polygon" or union.interiors:
        raise ValueError("Flip jig must form one connected opening without interior islands")
    difference = union.difference(polygon)
    small, depths = [], []
    for lobe in getattr(difference, "geoms", [difference]):
        if lobe.is_empty:
            continue
        depth = max(polygon_boundary.distance(Point(p)) for p in lobe.exterior.segmentize(.03).coords)
        if depth <= .6:
            small.append(lobe)
            depths.append(depth)
    first = set_precision(polygon.union(union_all(small, grid_size=.001)), .001)
    if first.geom_type != "Polygon" or first.interiors:
        raise ValueError("Flip jig requires one glove outline without interior cutouts")
    first_boundary = first.boundary
    extra = union.boundary.difference(first_boundary)
    if extra.geom_type == "MultiLineString":
        extra = linemerge(extra)
    lines = [line for line in getattr(extra, "geoms", [extra]) if not line.is_empty
             and max(first_boundary.distance(Point(p)) for p in line.segmentize(.03).coords) > .005]
    def path(coords):
        points = [complex(x, y) for x, y in coords]
        return Path(*(Line(a, b) for a, b in zip(points, points[1:])))
    first_path = path(first.exterior.coords)
    runs = [path(line.coords) for line in lines]
    if any(run.isclosed() for run in runs):
        raise ValueError("A jig extension unexpectedly forms a closed second cut")
    if sum(line.intersection(first_boundary).length for line in lines) > .001:
        raise ValueError("Jig extension overlaps the glove cut")
    total = first_boundary.union(union_all(lines))
    error = max(total.distance(Point(p)) for p in union.exterior.coords)
    if error > .005 or any(first_boundary.distance(Point(line.coords[i])) > .003
                           for line in lines for i in (0, -1)):
        raise ValueError("Jig extension does not meet the glove outline")
    if not union.buffer(.005).covers(scale(first, xfact=-1, origin=(axis, 0))):
        raise ValueError("The flipped glove does not fit the completed jig")
    if not first.buffer(.003).covers(Polygon(_samples(original))):
        raise ValueError("Jig cleanup would cut inside the original glove")
    return first_path, runs, {"axis": axis, "cuff_adjustment_mm": max(depths, default=0),
                              "boundary_error_mm": error, "jig_bounds": list(union.bounds)}


def flip_jig(original):
    """Return a closed first cut, open later cuts, and measurements in millimeters.

    The input is one upright glove outline in canvas coordinates. Its bottom 20%
    locates the cuff's reflection axis. Connected outline differences of at most
    0.6 mm are absorbed into the first cut to avoid nearly coincident cuff cuts.
    Curved outlines retain their curves. Old stepped templates use 0.001 mm
    polygon precision. Original single-sided geometry is handled separately.
    """
    if not original.isFinite():
        raise ValueError("Glove outline contains non-finite coordinates")
    contours = _paths(original)
    if len(contours) != 1 or not contours[0].isclosed():
        raise ValueError("Select one closed glove outline, with the hanging hole kept separate")
    bounds = original.computeTightBounds()
    if bounds.width() <= 0 or bounds.height() <= 0:
        raise ValueError("Glove outline has no area")
    polygon_outline = (all(isinstance(segment, Line) for segment in contours[0])
                       or sum(isinstance(segment, Line) for segment in contours[0]) > 500)
    offset = 0j
    if not polygon_outline:
        # Skia uses float32 coordinates. Center curved boolean operations to
        # avoid tiny reversed seams when reflecting translated outlines.
        offset = complex(bounds.centerX(), bounds.centerY())
        original = skia.Path(original)
        original.offset(-offset.real, -offset.imag)
        bounds, contours = original.computeTightBounds(), _paths(original)
    source_polygon = Polygon(_samples(contours[0]))
    if not source_polygon.is_valid:
        raise ValueError("Glove outline intersects itself")
    cuff = skia.Op(original, skia.Path.Rect(skia.Rect.MakeLTRB(
        bounds.left()-1, bounds.top()+bounds.height()*.8, bounds.right()+1, bounds.bottom()+1)),
        skia.PathOp.kIntersect_PathOp).computeTightBounds()
    axis = cuff.centerX()
    if polygon_outline:
        return _polygon_jig(contours[0], axis)
    mirrored = skia.Path(original)
    mirrored.transform(skia.Matrix.MakeAll(-1, 0, 2*axis, 0, 1, 0, 0, 0, 1))
    union = skia.Op(original, mirrored, skia.PathOp.kUnion_PathOp)
    original_line = LineString(_samples(contours[0]))
    difference = skia.Op(union, original, skia.PathOp.kDifference_PathOp)
    first, depths = skia.Path(original), []
    for lobe in _paths(difference):
        depth = max(original_line.distance(Point(p)) for p in _samples(lobe))
        if depth <= .6:
            first = skia.Op(first, _native(lobe), skia.PathOp.kUnion_PathOp)
            depths.append(depth)
    first_paths, union_paths = _paths(first), _paths(union)
    if len(first_paths) != 1 or not first_paths[0].isclosed() or len(union_paths) != 1:
        raise ValueError("Glove geometry did not produce one continuous jig opening")
    first_path, outer = first_paths[0], union_paths[0]
    jig_bounds = [value + (offset.real if index % 2 == 0 else offset.imag)
                  for index, value in enumerate(union.computeTightBounds())]
    first_line = LineString(_samples(first_path, .025))
    flags = [max(first_line.distance(Point(p.real, p.imag)) for p in
                 (segment.point(t) for t in np.linspace(0, 1, 11))) > .004 for segment in outer]
    if not any(flags):
        return first_path.translated(offset), [], {"axis": axis + offset.real, "cuff_adjustment_mm": max(depths, default=0),
                                                   "boundary_error_mm": 0, "jig_bounds": jig_bounds}
    if all(flags):
        raise ValueError("No shared boundary found between the glove and its jig")
    start = flags.index(False)
    segments = list(outer)[start:] + list(outer)[:start]
    flags = flags[start:] + flags[:start]
    runs, run = [], []
    for segment, extra in zip(segments, flags):
        if extra:
            run.append(deepcopy(segment))
        elif run:
            runs.append(Path(*run))
            run = []
    if run:
        runs.append(Path(*run))
    for run in runs:
        endpoints = []
        for point in (run.start, run.end):
            candidates = []
            for segment in first_path:
                nearest = minimize_scalar(lambda t: abs(segment.point(t)-point)**2,
                                          bounds=(0, 1), method="bounded")
                candidates.extend(segment.point(t) for t in (0, nearest.x, 1))
            endpoints.append(min(candidates, key=lambda p: abs(p-point)))
        if max(abs(endpoints[0]-run.start), abs(endpoints[1]-run.end)) > .008:
            raise ValueError("Jig extension does not meet the glove outline")
        run[0].start, run[-1].end = endpoints
    total = first_line
    for run in runs:
        line = LineString(_samples(run, .025))
        if run.isclosed() or line.intersection(first_line).length > .01:
            raise ValueError("Jig extension would repeat part of the glove cut")
        total = total.union(line)
    error = max(total.distance(Point(p)) for p in _samples(outer, .05))
    first_polygon = Polygon(_samples(first_path))
    jig_polygon = Polygon(_samples(outer))
    if error > .008 or not first_polygon.buffer(.005).covers(source_polygon):
        raise ValueError("Jig cleanup would change the intended cut boundary")
    if not jig_polygon.buffer(.005).covers(scale(first_polygon, xfact=-1, origin=(axis, 0))):
        raise ValueError("The flipped glove does not fit the completed jig")
    return first_path.translated(offset), [run.translated(offset) for run in runs], {
        "axis": axis + offset.real, "cuff_adjustment_mm": max(depths, default=0),
        "boundary_error_mm": error, "jig_bounds": jig_bounds}


def _set_shape(display, path, closed):
    bounds = _native(path).computeTightBounds()
    display.pop("vectorRef", None)
    # svgpathtools' closed serialization removes the last segment, even a curve.
    display.update(type="PATH", dPath=path.d() + (" Z" if closed else ""),
                   x=bounds.left(), y=bounds.top(), width=bounds.width(), height=bounds.height(),
                   transform=[1, 0, 0, 1, 0, 0], offsetX=0, offsetY=0, graphicX=0, graphicY=0,
                   scale={"x": 1, "y": 1}, angle=0, skew={"x": 0, "y": 0},
                   localSkew={"x": 0, "y": 0}, pivot={"x": 0, "y": 0},
                   isCompoundPath=False, isClosePath=closed, isFill=False)
    display["fill"]["visible"] = False
    display["stroke"]["visible"] = True


def _display_path(entries, display):
    geometry = deepcopy(display)
    if "vectorRef" in geometry:
        ref = geometry["vectorRef"]
        if ref.get("bucketType") != "svg" or ref.get("originalField") != "dPath":
            raise ValueError("Glove outline must use an SVG vector path")
        for name, value in entries.items():
            if name.startswith("vectors/svg/data-"):
                path = json.loads(value)["entries"].get(ref["vectorHash"])
                if path:
                    geometry["dPath"] = path
                    break
    return vector_path(geometry)


def _check_upright(outline):
    transform = outline.get("transform", [])
    if len(transform) != 6 or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in transform):
        raise ValueError("Glove outline needs a finite six-value transform")
    a, b, c, d, x, y = transform
    if a == 0 or d <= 0 or abs(b) > 1e-8 or abs(c) > 1e-8:
        raise ValueError("Glove outline must be upright, without rotation, vertical flip or skew")


def _matching_processing(source, generated, profiles, saved):
    if source["activeMode"] != generated["activeMode"] or source["modes"].keys() != generated["modes"].keys():
        return False
    pairs = list(saved["displayIdMap"].items())
    pairs.extend((saved["outlineId"], arc_id) for arc_id in saved["arcIds"])
    for name, mode in source["modes"].items():
        clone = generated["modes"][name]
        if ({k: v for k, v in (mode.get("data") or {}).items() if k not in {"pathPlanning", "isProcessByLayer"}}
                != {k: v for k, v in (clone.get("data") or {}).items() if k not in {"pathPlanning", "isProcessByLayer"}}):
            return False
        assignments = []
        for current in (mode, clone):
            settings = {}
            effective_profiles = {**profiles, **current.get("profiles", {})}
            for binding in current["bindings"]:
                if binding.get("shadowOf"):
                    continue
                profile = effective_profiles[binding["baseProfileId"]]
                values = {"processingType": profile["processingType"], **profile.get("values", {})}
                for patch_id in binding.get("patchIds", []):
                    values.update(current["patches"][patch_id].get("overrides", {}))
                for display_id in binding["displayIds"]:
                    settings.setdefault(display_id, []).append(values)
            assignments.append(settings)
        ignored, clone_ignored = set(mode.get("ignoredDisplayIds", [])), set(clone.get("ignoredDisplayIds", []))
        for source_id, target_id in pairs:
            if (assignments[0].get(source_id) != assignments[1].get(target_id)
                    or (source_id in ignored) != (target_id in clone_ignored)):
                return False
    return True


def _jig_layer_orders(displays, mode, profiles, saved):
    # Studio reverses ascending saved layer order into native layer IDs. The
    # compiler runs those IDs ascending, so higher saved ranks execute first.
    roles = {identity: 3 for identity in saved.get("innerCutIds", [])}
    roles[saved["generatedOutlineId"]] = 2
    roles.update({identity: 1 for identity in saved["arcIds"]})
    if not roles.keys() <= {display["id"] for display in displays}:
        raise ValueError("Flip jig cut roles refer to missing objects; rebuild the jig")
    operations = processing_operations(mode, {**profiles, **mode.get("profiles", {})})
    orders = {}
    for display in displays:
        operation = operations.get(display["id"], set())
        if display["id"] in roles:
            if operation != {"VECTOR_CUTTING"}:
                raise ValueError("Every flip-jig cut role must be assigned Cut")
            rank = roles[display["id"]]
        elif operation == {"VECTOR_CUTTING"}:
            raise ValueError("Other glove cuts must be closed inside the outline; rebuild the jig")
        elif operation & {"VECTOR_ENGRAVING", "FILL_VECTOR_ENGRAVING", "BITMAP_ENGRAVING"}:
            rank = 4
        else:
            continue
        tag = display["layerTag"]
        if tag in orders and orders[tag] != rank:
            raise ValueError("Engraving, inner holes, glove outline and jig extensions need separate layers")
        orders[tag] = rank
    return orders


def smooth_glove_top(entries, canvas_id, outline_id, hole_id):
    """Replace an original template's scalloped hanging-hole crown with a dome.

    Only the top cut path changes. The dome keeps 2 mm above the hanging hole,
    joins the existing body 2 mm below it, and must contain all engraving and the
    hole before the edited project is returned. Apply to the single-sided source
    before generating its flip jig.
    """
    result = dict(entries)
    canvas, displays = load_canvas(result, canvas_id)
    outline = next((d for d in displays if d["id"] == outline_id), None)
    hole = next((d for d in displays if d["id"] == hole_id), None)
    if outline is None or hole is None or outline is hole:
        raise ValueError("Select the separate outer outline and hanging hole")
    if flip_jig_roles(canvas, displays) or JIG_COLOR in canvas.get("layerData", {}):
        raise ValueError("Smooth the single-sided source before generating its flip jig")
    _check_upright(outline)
    old_path, hole_path = _display_path(entries, outline), _display_path(entries, hole)
    contours = _paths(old_path)
    if len(contours) != 1 or not contours[0].isclosed():
        raise ValueError("Top cleanup requires one closed outer outline")
    path = contours[0]
    hb = hole_path.computeTightBounds()
    shoulder_y = hb.bottom() + 2
    top = complex(hb.centerX(), hb.top() - 2)
    intersections = []
    for i, segment in enumerate(path):
        coefficients = segment.poly().coeffs.imag.copy()
        coefficients[-1] -= shoulder_y
        for t in np.roots(coefficients):
            if abs(t.imag) < 1e-8 and -1e-9 <= t.real <= 1+1e-9:
                t = min(1, max(0, float(t.real)))
                point = segment.point(t)
                if not any(abs(point-q[2]) < .001 for q in intersections):
                    intersections.append((i, t, point))
    if len(intersections) != 2:
        raise ValueError("Cannot identify two clean shoulders below the hanging-hole crown")
    intersections.sort(key=lambda item: item[0] + item[1])
    (i, t, left), (j, u, right) = intersections
    def arc(start_i, start_t, end_i, end_t):
        segments = [path[start_i].cropped(start_t, 1)] if start_t < 1 else []
        index = (start_i+1) % len(path)
        while index != end_i:
            segments.append(deepcopy(path[index]))
            index = (index+1) % len(path)
        if end_t > 0:
            segments.append(path[end_i].cropped(0, end_t))
        return Path(*segments)
    candidates = [arc(i, t, j, u), arc(j, u, i, t)]
    body = max(candidates, key=lambda part: part.bbox()[3])
    start, end = body.end, body.start
    if not min(start.real, end.real) < top.real < max(start.real, end.real):
        raise ValueError("Hanging hole is not centered between the glove shoulders")
    # Average the stepped source edge over 2 mm instead of copying one pixel step.
    distance = min(2/body.length(), .1)
    tangent_start = start-body.point(1-distance)
    tangent_end = body.point(distance)-end
    tangent_start /= abs(tangent_start)
    tangent_end /= abs(tangent_end)
    width_start, width_end = abs(start.real-top.real), abs(end.real-top.real)
    cap = [CubicBezier(start, start+tangent_start*width_start*.6,
                       top+complex((start.real-top.real)*.45, 0), top),
           CubicBezier(top, top+complex((end.real-top.real)*.45, 0),
                       end-tangent_end*width_end*.6, end)]
    smoothed = Path(*body, *cap)
    shape_polygon = Polygon(_samples(smoothed))
    if not smoothed.isclosed() or not shape_polygon.is_valid:
        raise ValueError("Smoothed top would intersect itself")
    hole_polygon = Polygon(_samples(_paths(hole_path)[0]))
    if not shape_polygon.covers(hole_polygon):
        raise ValueError("Smoothed top would open the hanging hole")
    hole_margin = shape_polygon.boundary.distance(hole_polygon)
    if hole_margin < 1.5:
        raise ValueError("Smoothed top would leave less than 1.5 mm around the hanging hole")
    project = json.loads(entries["project.json"])
    device = json.loads(entries[f"devices/device-{project['activeDeviceId']}.json"])
    processing = device["processing"][canvas_id]
    operations = processing_operations(processing["modes"][processing["activeMode"]],
                                       json.loads(entries["profiles.json"])["profiles"])
    for display in displays:
        if operations.get(display["id"], set()) & {"FILL_VECTOR_ENGRAVING", "VECTOR_ENGRAVING"}:
            # The changed dome is convex. Keeping every upper control point inside
            # it also keeps the Bézier curves inside, without fragile boolean ops
            # on the old template's thousands of tiny engraved subpaths.
            points = [(p.x(), p.y()) for p in _display_path(entries, display).getPoints()
                      if p.y() <= shoulder_y]
            if points and not shape_polygon.buffer(.002).covers(MultiPoint(points)):
                raise ValueError("Smoothed top would cut into engraving")
    # Native paths use float32 coordinates. Repeating cleanup must not rewrite
    # an already matching dome just because parsing rounded its control points.
    same_shape = len(path) == len(smoothed) and all(
        type(a) is type(b) and all(abs(p-q) < .00001 for p, q in zip(a.bpoints(), b.bpoints()))
        for a, b in zip(path, smoothed))
    if not same_shape:
        _set_shape(outline, smoothed, True)
        write_canvas(result, canvas, displays)
    return result, {"hole_margin_mm": hole_margin, "top_y_mm": top.imag,
                    "shoulder_y_mm": shoulder_y, "removed_height_mm": top.imag-old_path.computeTightBounds().top()}


def add_flip_jig(entries, canvas_id, outline_id):
    """Return an edited project, new canvas ID and geometry measurements.

    The source canvas becomes the clearly named single-sided version. Its drawing
    objects and processing remain unchanged. The new double-sided canvas retains
    editable text and inherits the selected outline's cutting settings.
    """
    result = dict(entries)
    project = json.loads(result["project.json"])
    canvas, displays = load_canvas(result, canvas_id)
    if flip_jig_roles(canvas, displays) or JIG_COLOR in canvas.get("layerData", {}):
        raise ValueError("Canvas already contains jig extensions; select its original single-sided canvas")
    outline = next((d for d in displays if d["id"] == outline_id), None)
    if outline is None:
        raise ValueError(f"Glove outline {outline_id} is not on canvas {canvas_id}")
    _check_upright(outline)
    active_device = json.loads(result[f"devices/device-{project['activeDeviceId']}.json"])
    processing = active_device["processing"][canvas_id]
    profiles = json.loads(result["profiles.json"])["profiles"]
    mode = processing["modes"][processing["activeMode"]]
    operations = processing_operations(mode, profiles)
    if operations.get(outline_id) != {"VECTOR_CUTTING"}:
        raise ValueError("Selected glove outline must be assigned to Cut")
    geometry = _display_path(result, outline)
    source_state = {"canvas": {k: v for k, v in canvas.items() if k != "title"},
                    "displays": displays, "profiles": profiles,
                    "processing": {device_id: json.loads(result[f"devices/device-{device_id}.json"])["processing"][canvas_id]
                                   for device_id in project["modules"]["devices"]}}
    fingerprint = hashlib.sha256(json.dumps(source_state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    drawing_state = {"canvas": source_state["canvas"], "displays": displays,
                     "outlinePath": _svg(geometry)}
    drawing_fingerprint = hashlib.sha256(json.dumps(drawing_state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    existing, unlinked = [], []
    for cid in project["modules"]["canvases"]:
        candidate, drawings = load_canvas(result, cid)
        roles = flip_jig_roles(candidate, drawings)
        for saved in roles:
            if saved.get("sourceCanvasId") == canvas_id and saved.get("outlineId") == outline_id:
                existing.append((cid, saved))
            elif (saved.get("sourceCanvasId") == canvas_id
                  or saved.get("sourceCanvasId") not in project["modules"]["canvases"]):
                unlinked.append(cid)
        if not roles and (candidate.get("title", "").endswith(DOUBLE_SIDED)
                          or any("jig extension" in drawing.get("name", "").lower() for drawing in drawings)):
            unlinked.append(cid)
    if len(existing) > 1:
        raise ValueError("Source canvas already has multiple generated flip jigs")
    if not existing and unlinked:
        raise ValueError("Existing flip jig found without a reliable link to this source outline; use the existing canvas or regenerate from the original source project")
    if existing:
        cid, saved = existing[0]
        generated_canvas, generated_displays = load_canvas(result, cid)
        for device_id in project["modules"]["devices"]:
            device = json.loads(result[f"devices/device-{device_id}.json"])
            for mode in device["processing"][cid]["modes"].values():
                planning = mode.get("data") or {}
                if planning.get("pathPlanning") != "custom" or planning.get("isProcessByLayer") is not True:
                    raise ValueError("Flip jig needs native custom planning with layer order enabled; rebuild the jig")
                if not all(key in saved for key in ("generatedOutlineId", "innerCutIds", "arcIds")):
                    raise ValueError("Existing flip jig has no verified cut roles; rebuild the jig")
                orders = _jig_layer_orders(generated_displays, mode, profiles, saved)
                ranks = {tag: generated_canvas["layerData"][tag].get("order") for tag in orders}
                if (any(type(rank) not in (int, float) or not math.isfinite(rank) for rank in ranks.values())
                        or any(ranks[a] <= ranks[b] for a in orders for b in orders if orders[a] > orders[b])):
                    raise ValueError("Flip jig layer order must run engraving, inner holes, outline, then extensions; rebuild the jig")
        if saved.get("sourceDrawingFingerprint") is None:
            if saved.get("sourceFingerprint") != fingerprint:
                raise ValueError("Existing flip jig found, but its single-sided source changed or was normalized; use the existing canvas or regenerate from the original source project")
            return result, cid, deepcopy(saved["measurements"])
        if saved["sourceDrawingFingerprint"] != drawing_fingerprint:
            raise ValueError("Existing flip jig found, but its single-sided source changed or was normalized; use the existing canvas or regenerate from the original source project")
        for device_id in project["modules"]["devices"]:
            device = json.loads(result[f"devices/device-{device_id}.json"])
            if not _matching_processing(device["processing"][canvas_id], device["processing"][cid], profiles, saved):
                raise ValueError("Single-sided and flip-jig processing settings differ; apply the same preset to both canvases or rebuild the jig")
        return result, cid, deepcopy(saved["measurements"])
    first, arcs, info = flip_jig(geometry)
    title = canvas.get("title", "")
    if title.endswith(SINGLE_SIDED):
        title = title.removesuffix(SINGLE_SIDED).rstrip(" -")
        prefix = title + " - " if title else ""
    else:
        prefix = title + " - " if title and len(project["modules"]["canvases"]) > 1 else ""
    canvas["title"] = prefix + SINGLE_SIDED
    write_canvas(result, canvas, displays)
    new_id = clone_canvas(result, canvas_id, prefix + DOUBLE_SIDED)
    profiles = json.loads(result["profiles.json"])["profiles"]
    new_canvas, new_displays = load_canvas(result, new_id)
    # Cloning retains display order while remapping IDs.
    new_outline = new_displays[displays.index(outline)]
    _set_shape(new_outline, first, True)
    new_outline["name"] = "Glove outline - first cut"
    inside = Polygon(_samples(first)).buffer(.005)
    inner_ids = []
    for source, target in zip(displays, new_displays):
        if source["id"] != outline_id and operations.get(source["id"]) == {"VECTOR_CUTTING"}:
            contours = _paths(_display_path(result, source))
            if contours and all(path.isclosed() and inside.covers(Polygon(_samples(path))) for path in contours):
                inner_ids.append(target["id"])
    if arcs:
        new_canvas["layerData"][JIG_COLOR] = {
            "name": "Jig extensions - after glove", "order": 1,
            "visible": new_canvas["layerData"][new_outline["layerTag"]].get("visible", True),
        }
    extra_ids = []
    for i, arc in enumerate(arcs):
        display = deepcopy(new_outline)
        display.update(id=str(uuid4()), sourceId=str(uuid4()), name=f"Jig extension {i+1} - after glove",
                       layerTag=JIG_COLOR, layerColor=JIG_COLOR,
                       zOrder=max(d.get("zOrder", 0) for d in new_displays)+1)
        _set_shape(display, arc, False)
        display["stroke"]["color"] = display["fill"]["color"] = int(JIG_COLOR[1:], 16)
        new_displays.append(display)
        extra_ids.append(display["id"])
    info["jig_arcs"] = len(arcs)
    saved = {
        "sourceCanvasId": canvas_id, "outlineId": outline_id,
        "generatedOutlineId": new_outline["id"], "innerCutIds": inner_ids, "arcIds": extra_ids,
        "displayIdMap": {source["id"]: target["id"]
                       for source, target in zip(displays, new_displays)},
        "sourceFingerprint": fingerprint, "sourceDrawingFingerprint": drawing_fingerprint,
        "measurements": info,
    }
    if new_outline.get("customData") is None:
        new_outline["customData"] = {}
    new_outline["customData"].setdefault("xtoolConv", {})["flipJig"] = saved
    for device_id in project["modules"]["devices"]:
        key = f"devices/device-{device_id}.json"
        device = json.loads(result[key])
        for mode in device["processing"][new_id]["modes"].values():
            bindings = [b for b in mode["bindings"] if new_outline["id"] in b["displayIds"] and not b.get("shadowOf")]
            if len(bindings) != 1:
                raise ValueError("Glove outline needs exactly one processing assignment in every mode")
            bindings[0]["displayIds"].extend(extra_ids)
            if new_outline["id"] in mode.get("ignoredDisplayIds", []):
                mode["ignoredDisplayIds"].extend(extra_ids)
            if mode.get("data") is None:
                mode["data"] = {}
            mode["data"].update(pathPlanning="custom", isProcessByLayer=True)
            for tag, rank in _jig_layer_orders(new_displays, mode, profiles, saved).items():
                new_canvas["layerData"][tag]["order"] = rank
        result[key] = encode(device)
    write_canvas(result, new_canvas, new_displays)
    project = json.loads(result["project.json"])
    project["activeCanvasId"] = new_id
    result["project.json"] = encode(project)
    refresh_cover(result)
    return result, new_id, info
