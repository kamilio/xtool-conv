"""Render xTool Studio v2 ZIP projects as black-and-white laser previews."""

import argparse
from collections import Counter
from io import BytesIO
import json
import math
from pathlib import Path
import sys
from zipfile import BadZipFile, ZipFile

from fontTools.pens.basePen import BasePen
from fontTools.svgLib.path import parse_path
from PIL import Image, ImageOps
import potrace
import skia


DPI = 300
LINE_WIDTH_MM = 0.15
MARGIN_MM = 2
VECTOR_OPERATIONS = {"VECTOR_CUTTING", "VECTOR_ENGRAVING", "FILL_VECTOR_ENGRAVING"}


class PathPen(BasePen):
    """Feed the SVG path parser into Skia without flattening curves."""

    def __init__(self):
        super().__init__()
        self.path = skia.Path()

    def _moveTo(self, point):
        self.path.moveTo(*point)

    def _lineTo(self, point):
        self.path.lineTo(*point)

    def _curveToOne(self, p1, p2, p3):
        self.path.cubicTo(*p1, *p2, *p3)

    def _qCurveToOne(self, p1, p2):
        self.path.quadTo(*p1, *p2)

    def _closePath(self):
        self.path.close()


def matrix(display):
    a, b, c, d, e, f = display["transform"]
    return skia.Matrix.MakeAll(a, c, e, b, d, f, 0, 0, 1)


def vector_path(display, archive=None):
    kind = display["type"]
    if kind == "TEXT":
        if not display.get("charJSONs"):
            raise ValueError("Text has no saved glyph outlines")
        path = skia.Path()
        for char in display["charJSONs"]:
            # Saved glyphs already carry their canvas transforms.
            path.addPath(vector_path(char, archive))
        return path
    if kind == "PATH":
        geometry = display.get("dPath")
        reference = display.get("vectorRef")
        if not geometry and reference and archive is not None:
            if reference["bucketType"] != "svg" or reference["originalField"] != "dPath":
                raise ValueError(f"Unsupported vector reference: {reference}")
            for name in archive.namelist():
                if name.startswith("vectors/svg/data-") and name.endswith(".json"):
                    geometry = json.loads(archive.read(name))["entries"].get(reference["vectorHash"])
                    if geometry:
                        break
        if not geometry:
            raise ValueError("Path has no saved dPath geometry")
        pen = PathPen()
        parse_path(geometry, pen)
        path = pen.path
    elif kind == "CIRCLE":
        # Primitive dimensions include scale, unlike dPath coordinates.
        a, b, c, d, _, _ = display["transform"]
        width = display["width"] / math.hypot(a, b)
        height = display["height"] / math.hypot(c, d)
        path = skia.Path.Oval(skia.Rect.MakeWH(width, height))
    else:
        raise ValueError(f"Unsupported vector type: {kind}")
    rule = display.get("fillRule", "nonzero")
    if rule not in {"evenodd", "nonzero"}:
        raise ValueError(f"Unsupported fill rule: {rule}")
    path.setFillType(skia.PathFillType.kEvenOdd if rule == "evenodd" else skia.PathFillType.kWinding)
    path.transform(matrix(display))
    return path


def bitmap_path(display, archive):
    if display.get("mask") or display.get("warpLocalOffset"):
        raise ValueError("Masked or warped bitmaps are not supported")
    with Image.open(BytesIO(archive.read(display["resourcePath"]))) as source:
        rgba = source.convert("RGBA")
    if (display.get("modifyData") or {}).get("name") == "aiMatting" and not display.get("colorInverted"):
        # xTool's background-removed cutouts store the shape in alpha, even
        # when the foreground is almost white. Thresholding color loses it.
        mask = ImageOps.invert(rgba.getchannel("A"))
    else:
        rgb = rgba.convert("RGB")
        if display.get("colorInverted"):
            rgb = ImageOps.invert(rgb)
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgb, mask=rgba.getchannel("A"))
        gray = background.convert("L")
        histogram = gray.histogram()
        # Separate the dominant ink tone from white. Near-white compression
        # noise must not turn white interiors into solid engraved areas.
        ink_tone = max(range(255), key=histogram.__getitem__)
        threshold = (ink_tone + 255) / 2
        mask = gray.point(lambda value: 0 if value < threshold else 255)

    path = skia.Path()
    path.setFillType(skia.PathFillType.kEvenOdd)
    # Fit curves to source contours instead of magnifying pixel squares.
    # Discard isolated specks of at most two source pixels, preserving holes.
    for curve in potrace.Bitmap(mask).trace(turdsize=2):
        path.moveTo(curve.start_point.x, curve.start_point.y)
        for segment in curve:
            if segment.is_corner:
                path.lineTo(segment.c.x, segment.c.y)
                path.lineTo(segment.end_point.x, segment.end_point.y)
            else:
                path.cubicTo(segment.c1.x, segment.c1.y, segment.c2.x, segment.c2.y,
                             segment.end_point.x, segment.end_point.y)
        path.close()
    path.transform(skia.Matrix.Scale(display["originWidth"] / rgba.width,
                                     display["originHeight"] / rgba.height))
    path.transform(matrix(display))
    return path


def processing_operations(mode, profiles):
    operations = {}
    for binding in mode["bindings"]:
        if binding.get("shadowOf") or not binding.get("displayIds"):
            continue
        profile = profiles[binding["baseProfileId"]]
        operation = profile["processingType"]
        operation = profile.get("values", {}).get("processingType", operation)
        for patch_id in binding.get("patchIds", []):
            patch = mode["patches"][patch_id]
            operation = patch.get("overrides", {}).get("processingType", operation)
        if operation not in VECTOR_OPERATIONS | {"BITMAP_ENGRAVING"}:
            raise ValueError(f"Unsupported laser operation: {operation}")
        for display_id in binding["displayIds"]:
            operations.setdefault(display_id, set()).add(operation)
    return operations


def visible(display, canvas, ignored):
    if display["id"] in ignored:
        return False
    if not display.get("visible", True) or not display.get("visibleState", True):
        return False
    layer = canvas.get("layerData", {}).get(display.get("layerTag"), {})
    if not layer.get("visible", True):
        return False
    groups = display.get("groupTags", []) + [display.get("groupTag")]
    return all(canvas.get("groupData", {}).get(tag, {}).get("visible", True) for tag in groups)


def render_panel(displays, canvas, mode, profiles, archive, *, viewport=None):
    """Render saved geometry, optionally clipped to (x, y, width, height) in mm."""
    if viewport is not None:
        if (len(viewport) != 4 or not all(math.isfinite(value) for value in viewport)
                or viewport[2] <= 0 or viewport[3] <= 0):
            raise ValueError("Viewport must be finite X Y WIDTH HEIGHT in mm with positive width and height")
    operations = processing_operations(mode, profiles)
    ignored = set(mode.get("ignoredDisplayIds", []))
    marks = []
    bounds = skia.Rect.MakeEmpty()
    counts = Counter()
    for display in displays:
        if not visible(display, canvas, ignored):
            continue
        display_id = display["id"]
        if display_id not in operations:
            raise ValueError(f"No laser operation for object {display_id}")
        for operation in sorted(operations[display_id]):
            try:
                if display["type"] == "BITMAP":
                    if operation != "BITMAP_ENGRAVING":
                        raise ValueError(f"Bitmap assigned {operation}")
                    path = bitmap_path(display, archive)
                    fill = True
                    rect = matrix(display).mapRect(skia.Rect.MakeWH(display["originWidth"], display["originHeight"]))
                else:
                    if operation not in VECTOR_OPERATIONS:
                        raise ValueError(f"Vector assigned {operation}")
                    path = vector_path(display, archive)
                    fill = operation == "FILL_VECTOR_ENGRAVING"
                    rect = path.computeTightBounds()
                if not fill:
                    rect.outset(LINE_WIDTH_MM / 2, LINE_WIDTH_MM / 2)
                bounds.join(rect)
                marks.append((path, fill))
                counts[operation] += 1
            except (KeyError, ValueError, ZeroDivisionError) as error:
                raise ValueError(f"Object {display_id}: {error}") from error
    if not marks and viewport is None:
        return None, counts
    if viewport is None:
        bounds.outset(MARGIN_MM, MARGIN_MM)
        x, y, width_mm, height_mm = bounds.left(), bounds.top(), bounds.width(), bounds.height()
    else:
        x, y, width_mm, height_mm = viewport
    scale = DPI / 25.4
    if max(width_mm, height_mm) > 100_000_000 / scale:
        raise ValueError("Panel is too large to render")
    width = math.ceil(width_mm * scale)
    height = math.ceil(height_mm * scale)
    if width * height > 100_000_000:
        raise ValueError(f"Panel is too large to render: {width} x {height} pixels")
    surface = skia.Surface(width, height)
    drawing = surface.getCanvas()
    drawing.clear(skia.ColorWHITE)
    drawing.scale(scale, scale)
    drawing.translate(-x, -y)
    if viewport is not None:
        drawing.clipRect(skia.Rect.MakeXYWH(x, y, width_mm, height_mm))
    for path, fill in marks:
        paint = skia.Paint(Color=skia.ColorBLACK, AntiAlias=True)
        paint.setStyle(skia.Paint.kFill_Style if fill else skia.Paint.kStroke_Style)
        paint.setStrokeWidth(LINE_WIDTH_MM)
        paint.setStrokeJoin(skia.Paint.kRound_Join)
        drawing.drawPath(path, paint)
    png = bytes(surface.makeImageSnapshot().encodeToData())
    with Image.open(BytesIO(png)) as rendered:
        image = rendered.convert("L")
    return image, counts


def convert(source, output_dir, *, canvas_id=None, viewport=None):
    source, output_dir = Path(source), Path(output_dir)
    outputs = []
    with ZipFile(source) as archive:
        project = json.loads(archive.read("project.json"))
        if project.get("schemaMeta", {}).get("format") != "directory":
            raise ValueError("Expected an xTool Studio v2 directory-format .xs archive")
        canvas_ids = project["modules"]["canvases"]
        if canvas_id is not None and canvas_id not in canvas_ids:
            raise ValueError(f"Unknown canvas ID {canvas_id!r}. Available: {', '.join(canvas_ids)}")
        profiles = json.loads(archive.read("profiles.json"))["profiles"]
        device_id = project["activeDeviceId"]
        device = json.loads(archive.read(f"devices/device-{device_id}.json"))
        for number, current_id in enumerate(canvas_ids, 1):
            if canvas_id is not None and current_id != canvas_id:
                continue
            canvas = json.loads(archive.read(f"canvases/{current_id}.json"))
            if canvas.get("hidden"):
                if canvas_id is not None:
                    raise ValueError(f"Selected canvas {canvas_id!r} is hidden")
                continue
            processing = device["processing"][current_id]
            mode = processing["modes"][processing["activeMode"]]
            displays = []
            for index in canvas["chunkLayout"]["chunkIndexes"]:
                chunk = json.loads(archive.read(f"canvases/{current_id}/displays-{index}.json"))
                displays.extend(chunk["displays"])
            result, counts = render_panel(displays, canvas, mode, profiles, archive, viewport=viewport)
            if result is None:
                continue
            output_dir.mkdir(parents=True, exist_ok=True)
            destination = output_dir / f"{source.stem}-panel-{number}.png"
            result.save(destination, dpi=(DPI, DPI))
            outputs.append(destination)
            summary = ", ".join(f"{count} {op.lower()}" for op, count in sorted(counts.items()))
            print(f"{destination}: {result.width} x {result.height}, {summary}")
    if not outputs:
        raise ValueError("Project contains no enabled laser marks")
    return outputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="xTool Studio v2 .xs project")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--canvas", help="Render only this exact canvas ID from inspect")
    parser.add_argument("--viewport", type=float, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"),
                        help="Fixed viewport in saved canvas mm, with no margin or recentering (300 DPI)")
    args = parser.parse_args()
    try:
        convert(args.source, args.output_dir, canvas_id=args.canvas, viewport=args.viewport)
    except (OSError, BadZipFile, KeyError, ValueError) as error:
        print(f"xtool-conv: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
