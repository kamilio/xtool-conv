"""Edit native xTool .xs projects while retaining editable font text."""

from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
import time
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from fontTools.ttLib import TTFont
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.boundsPen import BoundsPen
import skia
import uharfbuzz as hb

from xtool_conv import vector_path, render_panel, processing_operations


DEFAULT_FONT = Path("/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def read_archive(source):
    """Read a safe, intact ZIP container, including projects awaiting repair."""
    with ZipFile(source) as archive:
        # ZipInfo.filename silently truncates at NUL; validate the original name.
        names = [info.orig_filename for info in archive.infolist()]
        if any(any(ord(char) < 32 for char in name) for name in names):
            raise ValueError("Invalid project archive path")
        names = [name for name in names if not name.endswith("/")]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate paths in project archive")
        for name in names:
            if (not name or name == "." or "\\" in name
                    or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
                    or str(PurePosixPath(name)) != name):
                raise ValueError("Invalid project archive path")
        # Reading each member verifies its CRC. A separate testzip() pass would
        # decompress the entire project twice, including large bitmap resources.
        entries = {name: archive.read(name) for name in names}
    return entries


def read_project(source):
    entries = read_archive(source)
    validate_project(entries)
    return entries


def validate_project(entries):
    """Check the native links Studio uses to load canvases and their artwork."""
    for name in entries:
        if (not isinstance(name, str) or not name or name == "." or "\\" in name
                or any(ord(char) < 32 for char in name) or PurePosixPath(name).is_absolute()
                or ".." in PurePosixPath(name).parts or str(PurePosixPath(name)) != name):
            raise ValueError("Invalid project archive path")

    def read_json(name):
        if name not in entries:
            raise ValueError(f"Missing project file: {name}")
        try:
            value = json.loads(entries[name])
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError(f"Invalid JSON in {name}: {error}") from None
        if not isinstance(value, dict):
            raise ValueError(f"{name}: expected a JSON object")
        return value

    project = read_json("project.json")
    if not isinstance(project.get("schemaMeta", {}), dict):
        raise ValueError("project.json: schemaMeta must be an object")
    if project.get("schemaMeta", {}).get("format") != "directory":
        raise ValueError("Expected a current directory-format .xs project")
    modules = project.get("modules", {})
    if not isinstance(modules, dict):
        raise ValueError("project.json: modules must be an object")
    for kind, active in (("canvases", "activeCanvasId"), ("devices", "activeDeviceId")):
        ids = modules.get(kind)
        if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i for i in ids):
            raise ValueError(f"project.json: modules.{kind} must list non-empty IDs")
        if len(ids) != len(set(ids)):
            raise ValueError(f"project.json: duplicate IDs in modules.{kind}")
        if project.get(active) not in ids:
            raise ValueError(f"project.json: {active} is not listed in modules.{kind}")

    vectors, vector_indexes = {}, {}
    for name in entries:
        parts = PurePosixPath(name).parts
        if len(parts) == 3 and parts[0] == "vectors" and parts[2].startswith("data-") and name.endswith(".json"):
            bucket = vectors.setdefault(parts[1], {})
            values = read_json(name).get("entries")
            if not isinstance(values, dict):
                raise ValueError(f"{name}: entries must be an object")
            for key, value in values.items():
                if key in bucket and bucket[key] != value:
                    raise ValueError(f"{name}: conflicting vector data for {key!r}")
                bucket[key] = value

    canvas_displays = {}
    for canvas_id in modules["canvases"]:
        name = f"canvases/{canvas_id}.json"
        canvas = read_json(name)
        if canvas.get("id") != canvas_id:
            raise ValueError(f"{name}: id must be {canvas_id!r}")
        for field in ("layerData", "groupData"):
            values = canvas.get(field, {})
            if not isinstance(values, dict) or any(not isinstance(value, dict) for value in values.values()):
                raise ValueError(f"{name}: {field} must be an object of objects")
        layout = canvas.get("chunkLayout", {})
        if not isinstance(layout, dict):
            raise ValueError(f"{name}: chunkLayout must be an object")
        indexes = layout.get("chunkIndexes")
        if not isinstance(indexes, list) or any(type(i) is not int or i < 0 for i in indexes):
            raise ValueError(f"{name}: chunkIndexes must list non-negative integers")
        if len(indexes) != len(set(indexes)):
            raise ValueError(f"{name}: duplicate chunkIndexes")
        if layout.get("chunkCount") != len(indexes):
            raise ValueError(f"{name}: chunkCount does not match chunkIndexes")
        expected = {f"canvases/{canvas_id}/displays-{i}.json" for i in indexes}
        actual = {n for n in entries if n.startswith(f"canvases/{canvas_id}/displays-") and n.endswith(".json")}
        if actual - expected:
            raise ValueError(f"{name}: drawing chunks are not listed in chunkIndexes: {', '.join(sorted(actual - expected))}")
        displays = []
        ids = set()
        for index in indexes:
            chunk_name = f"canvases/{canvas_id}/displays-{index}.json"
            chunk = read_json(chunk_name)
            if chunk.get("canvasId") != canvas_id:
                raise ValueError(f"{chunk_name}: canvasId must be {canvas_id!r}; Studio cannot load artwork without the matching canvasId")
            if type(chunk.get("chunkIndex")) is not int or chunk["chunkIndex"] != index:
                raise ValueError(f"{chunk_name}: chunkIndex must be {index}; Studio cannot load artwork without the matching chunkIndex")
            if not isinstance(chunk.get("displays"), list):
                raise ValueError(f"{chunk_name}: displays must be a list")
            for display in chunk["displays"]:
                if not isinstance(display, dict):
                    raise ValueError(f"{chunk_name}: every display must be an object")
                display_id = display.get("id")
                if not isinstance(display_id, str) or not display_id or display_id in ids:
                    raise ValueError(f"{chunk_name}: missing or duplicate display id {display_id!r}")
                ids.add(display_id)
                groups = display.get("groupTags", [])
                if not isinstance(groups, list) or any(not isinstance(group, str) for group in groups):
                    raise ValueError(f"{chunk_name}: display {display_id!r} groupTags must be a list of strings")
                glyphs = display.get("charJSONs", [])
                if not isinstance(glyphs, list) or any(not isinstance(glyph, dict) for glyph in glyphs):
                    raise ValueError(f"{chunk_name}: display {display_id!r} charJSONs must be a list of objects")
                for item in [display, *glyphs]:
                    reference = item.get("vectorRef")
                    if reference is not None and not isinstance(reference, dict):
                        raise ValueError(f"{chunk_name}: display {display_id!r} vectorRef must be an object")
                    if reference:
                        bucket_type, vector_hash = reference.get("bucketType"), reference.get("vectorHash")
                        if not isinstance(bucket_type, str) or not isinstance(vector_hash, str):
                            raise ValueError(f"{chunk_name}: display {display_id!r} vectorRef requires bucketType and vectorHash strings")
                        if vector_hash not in vectors.get(bucket_type, {}):
                            raise ValueError(f"{chunk_name}: display {display_id!r} references a missing vector {vector_hash!r}")
                        if bucket_type not in vector_indexes:
                            index = read_json(f"vectors/{bucket_type}/index.json")
                            if not isinstance(index.get("entries"), dict):
                                raise ValueError(f"vectors/{bucket_type}/index.json: entries must be an object")
                            vector_indexes[bucket_type] = index["entries"]
                        if vector_hash not in vector_indexes[bucket_type]:
                            raise ValueError(f"{chunk_name}: vector {vector_hash!r} is missing from vectors/{bucket_type}/index.json; Studio cannot retain its geometry")
            displays.extend(chunk["displays"])
        if layout.get("displayCount") != len(displays):
            raise ValueError(f"{name}: displayCount is {layout.get('displayCount')!r}, but its chunks contain {len(displays)} displays")
        canvas_displays[canvas_id] = ids

    profiles = read_json("profiles.json").get("profiles")
    if not isinstance(profiles, dict) or any(not isinstance(profile, dict) for profile in profiles.values()):
        raise ValueError("profiles.json: profiles must be an object of profile objects")
    for profile_id, profile in profiles.items():
        if not isinstance(profile.get("processingType"), str):
            raise ValueError(f"profiles.json: profile {profile_id!r} processingType must be a string")
        if not isinstance(profile.get("values", {}), dict):
            raise ValueError(f"profiles.json: profile {profile_id!r} values must be an object")
    for device_id in modules["devices"]:
        name = f"devices/device-{device_id}.json"
        device = read_json(name)
        if device.get("id") != device_id:
            raise ValueError(f"{name}: id must be {device_id!r}")
        if not isinstance(device.get("processing", {}), dict):
            raise ValueError(f"{name}: processing must be an object")
        for canvas_id in modules["canvases"]:
            processing = device.get("processing", {}).get(canvas_id)
            if processing is None:
                raise ValueError(f"{name}: missing processing settings for canvas {canvas_id!r}")
            if not isinstance(processing, dict):
                raise ValueError(f"{name}: processing for canvas {canvas_id!r} must be an object")
            if processing.get("id") != canvas_id:
                raise ValueError(f"{name}: processing id does not match canvas {canvas_id!r}")
            modes = processing.get("modes", {})
            if not isinstance(modes, dict) or any(not isinstance(mode, dict) for mode in modes.values()):
                raise ValueError(f"{name}: modes for canvas {canvas_id!r} must be an object of mode objects")
            if not isinstance(processing.get("activeMode"), str):
                raise ValueError(f"{name}: activeMode must name a mode for canvas {canvas_id!r}")
            if processing.get("activeMode") not in modes:
                raise ValueError(f"{name}: activeMode is missing for canvas {canvas_id!r}")
            for mode_name, mode in modes.items():
                context = f"{name}: {canvas_id}/{mode_name}"
                embedded = mode.get("profiles", {})
                if not isinstance(embedded, dict) or any(not isinstance(value, dict) for value in embedded.values()):
                    raise ValueError(f"{context}: profiles must be an object of profile objects")
                for profile_id, profile in embedded.items():
                    if not isinstance(profile.get("processingType"), str):
                        raise ValueError(f"{context}: profile {profile_id!r} processingType must be a string")
                    if not isinstance(profile.get("values", {}), dict):
                        raise ValueError(f"{context}: profile {profile_id!r} values must be an object")
                ignored = mode.get("ignoredDisplayIds", [])
                if not isinstance(ignored, list) or any(not isinstance(identity, str) for identity in ignored):
                    raise ValueError(f"{context}: ignoredDisplayIds must be a list of strings")
                if mode.get("data") is not None and not isinstance(mode["data"], dict):
                    raise ValueError(f"{context}: data must be an object or null")
                if not isinstance(mode.get("bindings", []), list) or any(
                        not isinstance(binding, dict) for binding in mode.get("bindings", [])):
                    raise ValueError(f"{name}: {canvas_id}/{mode_name} bindings must be a list of objects")
                if not isinstance(mode.get("patches", {}), dict) or any(
                        not isinstance(patch, dict) for patch in mode.get("patches", {}).values()):
                    raise ValueError(f"{name}: {canvas_id}/{mode_name} patches must be an object of patch objects")
                for patch_id, patch in mode.get("patches", {}).items():
                    if not isinstance(patch.get("overrides", {}), dict):
                        raise ValueError(f"{context}: patch {patch_id!r} overrides must be an object")
                    if patch.get("material") is not None and not isinstance(patch["material"], dict):
                        raise ValueError(f"{context}: patch {patch_id!r} material must be an object or null")
                for binding in mode.get("bindings", []):
                    label = f"{name}: binding {binding.get('bindingId')!r}"
                    for field in ("displayIds", "patchIds"):
                        if not isinstance(binding.get(field, []), list) or any(
                                not isinstance(value, str) for value in binding.get(field, [])):
                            raise ValueError(f"{label}: {field} must be a list of strings")
                    # Studio retains bindings for deleted displays and unused modes.
                    if not canvas_displays[canvas_id].intersection(binding.get("displayIds", [])):
                        continue
                    if not isinstance(binding.get("bindingId"), str) or not binding["bindingId"]:
                        raise ValueError(f"{label}: bindingId must be a non-empty string")
                    if binding.get("canvasId") != canvas_id or binding.get("mode") != mode_name:
                        raise ValueError(f"{label} refers to the wrong canvas or processing mode")
                    if not isinstance(binding.get("baseProfileId"), str) or binding["baseProfileId"] not in profiles:
                        raise ValueError(f"{label} references a missing profile {binding.get('baseProfileId')!r}")
                    for patch_id in binding.get("patchIds", []):
                        if patch_id not in mode.get("patches", {}):
                            raise ValueError(f"{label} references a missing patch {patch_id!r}")
                        if not isinstance(mode["patches"][patch_id].get("profileId"), str):
                            raise ValueError(f"{label}: patch {patch_id!r} profileId must be a string")


def write_project(entries, destination):
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Output already exists: {destination}")
    validate_project(entries)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".xtool-project-", suffix=".xs", dir=destination.parent) as staged:
        with ZipFile(staged, "w", ZIP_DEFLATED) as archive:
            for name, value in entries.items():
                archive.writestr(name, value)
        staged.flush()
        os.fsync(staged.fileno())
        read_project(staged.name)
        try:
            os.link(staged.name, destination)
        except FileExistsError:
            raise ValueError(f"Output already exists: {destination}") from None


def clone_project(entries, name):
    entries = dict(entries)
    project = json.loads(entries["project.json"])
    project["projectId"] = str(uuid4())
    project["projectTraceID"] = project["projectId"]
    if project.get("customProjectData") is None:
        project["customProjectData"] = {}
    project["customProjectData"]["projectTraceID"] = project["projectId"]
    project["projectName"] = name
    project["created"] = project["modify"] = int(time.time() * 1000)
    entries["project.json"] = encode(project)
    return entries


def refresh_cover(entries):
    project = json.loads(entries["project.json"])
    profiles = json.loads(entries["profiles.json"])["profiles"]
    device = json.loads(entries[f"devices/device-{project['activeDeviceId']}.json"])
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    with ZipFile(data) as archive:
        cover = None
        for canvas_id in project["modules"]["canvases"]:
            canvas = json.loads(entries[f"canvases/{canvas_id}.json"])
            processing = device["processing"][canvas_id]
            mode = processing["modes"][processing["activeMode"]]
            displays = []
            for index in canvas["chunkLayout"]["chunkIndexes"]:
                displays.extend(json.loads(entries[f"canvases/{canvas_id}/displays-{index}.json"])["displays"])
            image, _ = render_panel(displays, canvas, mode, profiles, archive)
            if cover is None and image is not None:
                cover = image
        if cover is None:
            raise ValueError("Project contains no enabled artwork")
        output = BytesIO()
        cover.save(output, format="PNG")
        entries["resources/project-cover.png"] = output.getvalue()
    project["cover"] = "resources/project-cover.png"
    project["modify"] = int(time.time() * 1000)
    if project.get("versionInfo") is None:
        project["versionInfo"] = {}
    project["versionInfo"]["savedAt"] = project["modify"]
    entries["project.json"] = encode(project)


def set_text(display, text, font_file=DEFAULT_FONT, max_width=26):
    from fontTools.ttLib import TTLibError, TTLibFileIsCollectionError
    from fontTools.unicodedata import script as unicode_script
    import math
    import regex
    import unicodedata

    if not text.strip() or any(c in text for c in "\r\n\t"):
        raise ValueError("Personalized names must be non-empty single-line text")
    if regex.search(r"\p{Bidi_Control}", text):
        raise ValueError("Bidirectional formatting controls are not supported by left-to-right name editing")
    if any(unicodedata.bidirectional(c) in {"R", "AL", "AN"} for c in text):
        raise ValueError("Right-to-left characters are not supported by name editing")
    if display["type"] != "TEXT" or not display.get("charJSONs"):
        raise ValueError("Expected a native text object with saved glyphs")
    if (any(abs(display["transform"][i]) > 1e-8 for i in (1, 2))
            or any(display["transform"][i] <= 0 for i in (0, 3))
            or display.get("style", {}).get("curveY")):
        raise ValueError("Rotated, skewed, mirrored, collapsed or curved text is not supported by name editing")
    personalization = display.get("customData") or {}
    sizes = [("max_width", max_width)]
    sizes.extend((key, personalization[key]) for key in (
        "personalizationMaxWidth", "personalizationMaxHeight", "personalizationFontSize") if key in personalization)
    if "personalizationFontSize" not in personalization:
        sizes.append(("style.fontSize", display["style"].get("fontSize")))
    for label, value in sizes:
        try:
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError(f"{label} must be a finite positive number")
    max_width = min(max_width, personalization.get("personalizationMaxWidth", max_width))
    font_size = personalization.get("personalizationFontSize", display["style"].get("fontSize"))
    font_file = Path(font_file)
    font = None
    try:
        font = TTFont(font_file)
        glyphs = font.getGlyphSet()
    except TTLibFileIsCollectionError:
        raise ValueError(f"Font collections are not supported: {font_file}. Select a specific .ttf or .otf outline font file") from None
    except TTLibError as error:
        if font is not None:
            font.close()
        raise ValueError(f"Cannot load outline font {font_file}: {error}. Select a supported .ttf or .otf font file") from None
    units = font["head"].unitsPerEm
    unit_scale = 25.4 / units
    family = font["name"].getDebugName(1)
    subfamily = font["name"].getDebugName(2)
    face = hb.Face(font_file.read_bytes())
    hb_font = hb.Font(face)
    hb_font.scale = (units, units)
    runs = []
    run_start, run_script = 0, None
    # Leading neutral characters join the first strong script. Later Common
    # punctuation and Inherited marks stay with the preceding script run.
    for index, character in enumerate(text):
        script = unicode_script(character)
        if script in {"Zyyy", "Zinh", "Zzzz"}:
            continue
        if run_script is not None and script != run_script:
            runs.append((run_start, index, run_script))
            run_start = index
        run_script = script
    runs.append((run_start, len(text), run_script or "Zyyy"))
    shaped = []
    for start, end, script in runs:
        buffer = hb.Buffer()
        buffer.add_str(text[start:end])
        buffer.script = script
        buffer.guess_segment_properties()
        if buffer.direction != "ltr":
            raise ValueError("Name editing currently supports left-to-right text")
        hb.shape(hb_font, buffer)
        shaped.extend((info, position, start + info.cluster)
                      for info, position in zip(buffer.glyph_infos, buffer.glyph_positions))
    cluster_ends = sorted({cluster for _, _, cluster in shaped} | {len(text)})
    # Shaping can compose supported glyphs from code points absent in the cmap.
    missing = sorted({cluster for info, _, cluster in shaped if info.codepoint == 0})
    if missing:
        unsupported = ''.join(text[start:next(end for end in cluster_ends if end > start)] for start in missing)
        font.close()
        raise ValueError(f"Font cannot render: {unsupported}")
    old_bounds = vector_path(display).computeTightBounds()
    center_x, center_y = old_bounds.centerX(), old_bounds.centerY()
    glyph_data, by_gid, char_jsons, clusters = {}, {}, [], []
    cursor = 0
    scale = font_size / 72
    all_bounds = skia.Rect.MakeEmpty()
    template = display["charJSONs"][0]
    for index, (info, position, start) in enumerate(shaped):
        glyph_name = font.getGlyphName(info.codepoint)
        pen = SVGPathPen(glyphs)
        glyphs[glyph_name].draw(TransformPen(pen, (unit_scale, 0, 0, -unit_scale, 0, 0)))
        path = pen.getCommands()
        bounds_pen = BoundsPen(glyphs)
        glyphs[glyph_name].draw(bounds_pen)
        bounds = bounds_pen.bounds or (0, 0, 0, 0)
        x_min, y_min, x_max, y_max = [v * unit_scale for v in bounds]
        advance = position.x_advance * unit_scale
        glyph = {"dPath": path, "advanceWidth": font["hmtx"][glyph_name][0] * unit_scale,
                 "advanceHeight": units * unit_scale,
                 "leftBearing": x_min, "topBearing": 0,
                 "bbox": {"minX": x_min, "minY": y_min, "maxX": x_max, "maxY": y_max}}
        identity = {"gid": info.codepoint, "fontFamily": family, "fontSubfamily": subfamily, "fontSource": "system"}
        by_gid[json.dumps(identity, separators=(",", ":"), ensure_ascii=False)] = glyph
        end = next(c for c in cluster_ends if c > start)
        chars = text[start:end]
        glyph_data[chars] = glyph
        dx, dy = position.x_offset * unit_scale, -position.y_offset * unit_scale
        if path:
            char = deepcopy(template)
            char.update(id=str(uuid4()), dPath=path, zOrder=index, width=x_max - x_min, height=y_max - y_min,
                        transform=[scale, 0, 0, scale, (cursor + dx) * scale, dy * scale],
                        scale={"x": scale, "y": scale})
            char.pop("vectorRef", None)
            all_bounds.join(vector_path(char).computeTightBounds())
            char_jsons.append(char)
        utf_start, utf_end = len(text[:start].encode("utf-16-le")) // 2, len(text[:end].encode("utf-16-le")) // 2
        cluster = {"chars": chars, "logicalIndex": utf_start,
                   "span": {"start": utf_start, "end": utf_end},
                   "sourceSpan": {"start": utf_start, "end": utf_end},
                   "direction": "ltr", "bidiLevel": 0,
                   "glyphs": [{"gid": info.codepoint, "dx": dx, "dy": -dy, "advanceWidth": advance, "advanceHeight": 0}],
                   "advanceWidth": advance, "advanceHeight": 0, "graphemeCount": len(regex.findall(r"\X", chars)),
                   "fontFamily": family, "fontSubfamily": subfamily, "fontSource": "system"}
        if clusters and clusters[-1]["sourceSpan"] == cluster["sourceSpan"]:
            clusters[-1]["glyphs"].extend(cluster["glyphs"])
            clusters[-1]["advanceWidth"] += advance
        else:
            clusters.append(cluster)
        cursor += advance
    if all_bounds.isEmpty():
        raise ValueError("Name has no visible glyphs")
    fit = min(1, max_width / all_bounds.width(),
              personalization.get("personalizationMaxHeight", all_bounds.height()) / all_bounds.height())
    scale *= fit
    shift_x = center_x - all_bounds.centerX() * fit
    shift_y = center_y - all_bounds.centerY() * fit
    for char in char_jsons:
        char["transform"] = [scale, 0, 0, scale, char["transform"][4] * fit + shift_x, char["transform"][5] * fit + shift_y]
        char["scale"] = {"x": scale, "y": scale}
        bounds = vector_path(char).computeTightBounds()
        char["x"], char["y"] = bounds.left(), bounds.top()
        char["offsetX"] = char["graphicX"] = char["transform"][4]
        char["offsetY"] = char["graphicY"] = char["transform"][5]
    display.update(text=text, charJSONs=char_jsons, transform=[scale, 0, 0, scale, shift_x, shift_y],
                   scale={"x": scale, "y": scale}, offsetX=shift_x, offsetY=shift_y)
    bounds = vector_path(display).computeTightBounds()
    display.update(x=bounds.left(), y=bounds.top(), width=bounds.width(), height=bounds.height())
    display["style"].update(fontSize=font_size * fit, fontFamily=family, fontSubfamily=subfamily, fontSource="system", isWeld=False)
    hhea = font["hhea"]
    length = len(text.encode("utf-16-le")) // 2
    display["fontData"] = {"fontInfo": {"unitsPerEm": units, "lineHeight": (hhea.ascent - hhea.descent + hhea.lineGap) * unit_scale,
        "ascent": hhea.ascent * unit_scale, "descent": hhea.descent * unit_scale, "lineGap": hhea.lineGap * unit_scale},
        "glyphData": glyph_data, "glyphDataByGid": by_gid,
        "layout": {"paragraphDirection": "auto", "lines": [{"index": 0, "baseDirection": "ltr", "clusters": clusters,
        "sourceStart": 0, "sourceEnd": length, "hardBreakLength": 0,
        "breakOpportunities": [{"offset": length, "kind": "mandatory"}]}]}}
    font.close()


def edit_names(entries, text, *, match=None, font_file=DEFAULT_FONT, max_width=26, canvas_id=None):
    validate_project(entries)
    entries = dict(entries)
    project = json.loads(entries["project.json"])
    canvas_ids = project["modules"]["canvases"]
    if canvas_id is not None:
        if canvas_id not in canvas_ids:
            raise ValueError(f"Canvas {canvas_id!r} is not registered in project.json")
        canvas_ids = [canvas_id]
    chunks, texts = {}, []
    for canvas_id in canvas_ids:
        canvas = json.loads(entries[f"canvases/{canvas_id}.json"])
        for index in canvas["chunkLayout"]["chunkIndexes"]:
            path = f"canvases/{canvas_id}/displays-{index}.json"
            chunks[path] = json.loads(entries[path])
            texts.extend((path, display) for display in chunks[path]["displays"] if display["type"] == "TEXT")
    selected = [(path, display) for path, display in texts if match is not None and display["id"] == match]
    if len(selected) > 1:
        raise ValueError(f"Ambiguous text object ID {match!r}: it appears on multiple canvases")
    if not selected:
        selected = [(path, display) for path, display in texts
                    if (display.get("text") == match if match is not None
                        else display.get("name") == "Name — double-click to edit")]
    if not selected:
        target = f" for {match!r}" if match is not None else ""
        raise ValueError(f"No matching editable name objects{target}. Use --match with an exact text object ID or existing text")
    for path, display in selected:
        set_text(display, text, font_file, max_width)
    for path in {path for path, _ in selected}:
        entries[path] = encode(chunks[path])
    refresh_cover(entries)
    return entries, len(selected)
