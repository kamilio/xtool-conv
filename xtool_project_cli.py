"""Validate and assemble editable native xTool projects through local files."""

import argparse
from io import BytesIO
import json
import math
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from xtool_canvas import append_canvases, combine_canvases, load_canvas
from xtool_checks import validate_processing_project
from xtool_cloud import write_cloud_project
from xtool_jig import add_flip_jig
from xtool_native import check_native_project
import xtool_presets
from xtool_project import read_archive, read_project, refresh_cover
from xtool_repair import repair_project


def select(items, value, kind, name_key):
    matches = [item for item in items if item["id"] == value]
    if not matches:
        matches = [item for item in items if item.get(name_key) == value]
    if len(matches) == 1:
        return matches[0]["id"]
    choices = ", ".join(f"{item.get(name_key, '')!r} ({item['id']})" for item in matches or items)
    if matches:
        raise ValueError(f"Ambiguous {kind} {value!r}. Use an ID: {choices}")
    raise ValueError(f"No {kind} matches {value!r}. Available: {choices}")


def inspect_project(entries):
    from xtool_conv import bitmap_path, vector_path, visible

    def geometry(display, archive):
        try:
            path = bitmap_path(display, archive) if display['type'] == 'BITMAP' else vector_path(display, archive)
            if path.isEmpty():
                raise ValueError("Empty geometry")
            bounds = path.computeTightBounds()
            return {"transformed_bounds": {"x": bounds.left(), "y": bounds.top(),
                    "width": bounds.width(), "height": bounds.height()},
                    "bounds_source": "traced bitmap" if display['type'] == 'BITMAP' else "saved vector geometry"}
        except (ValueError, KeyError, ZeroDivisionError) as error:
            return {"transformed_bounds": None, "bounds_error": str(error)}

    project = json.loads(entries["project.json"])
    device = json.loads(entries[f"devices/device-{project['activeDeviceId']}.json"])
    profiles = json.loads(entries["profiles.json"])["profiles"]
    canvases = []
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    with ZipFile(data) as archive:
        for canvas_id in project["modules"]["canvases"]:
            canvas, displays = load_canvas(entries, canvas_id)
            processing = device["processing"][canvas_id]
            mode = processing["modes"][processing["activeMode"]]
            active_profiles = {**profiles, **mode.get("profiles", {})}
            assignments = {display["id"]: [] for display in displays}
            for binding in mode.get("bindings", []):
                if binding.get("shadowOf") or not assignments.keys() & set(binding.get("displayIds", [])):
                    continue
                profile = active_profiles[binding["baseProfileId"]]
                values = {"processingType": profile["processingType"], **profile.get("values", {})}
                material = {}
                for patch_id in binding.get("patchIds", []):
                    patch = mode["patches"][patch_id]
                    values.update(patch.get("overrides", {}))
                    material.update(patch.get("material") or {})
                for key in ("materialType", "materialId", "paramSource", "paramSchemeId", "planType"):
                    if key in values:
                        material[key] = values[key]
                assignment = {"bindingId": binding["bindingId"], "values": values}
                if material:
                    assignment["material"] = material
                for display_id in binding.get("displayIds", []):
                    if display_id in assignments:
                        assignments[display_id].append(assignment)
            ignored = set(mode.get("ignoredDisplayIds", []))
            mode_data = mode.get("data") or {}
            canvases.append({"id": canvas_id, "title": canvas.get("title") or canvas_id, "hidden": canvas.get("hidden", False),
                             "processing": {"activeMode": processing["activeMode"], "data": mode_data},
                             "displays": len(displays), "objects": [
                                 {"id": display["id"], "name": display.get("name", ""), "type": display["type"],
                                  **({"text": display["text"]} if display["type"] == "TEXT" and "text" in display else {}),
                                  **{key: display[key] for key in ("x", "y", "width", "height", "transform") if key in display},
                                  **geometry(display, archive),
                                  "enabled": not canvas.get("hidden", False) and visible(display, canvas, ignored),
                                  "processing": assignments[display["id"]]}
                                 for display in displays]})
    return {"project": project.get("projectName") or project.get("projectId", ""),
            "active_canvas_id": project["activeCanvasId"], "canvases": canvases}


def combine_layout(path):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate layout field {key!r}; field names must be unique within each JSON object")
            result[key] = value
        return result

    layout = json.loads(path.read_text(), object_pairs_hook=unique_fields)
    if not isinstance(layout, dict) or set(layout) != {"name", "canvases"}:
        raise ValueError("Layout must contain name and canvases")
    if not isinstance(layout["name"], str) or not layout["name"].strip():
        raise ValueError("Layout name must be non-empty text")
    canvases = layout["canvases"]
    if not isinstance(canvases, dict) or not canvases:
        raise ValueError("Layout canvases must contain at least one output canvas")
    groups, cache = {}, {}
    for title, placements in canvases.items():
        if not title.strip() or not isinstance(placements, list) or not placements:
            raise ValueError("Every output canvas needs a title and at least one source")
        groups[title] = []
        for index, placement in enumerate(placements):
            label = f"Canvas {title!r}, source {index + 1}"
            if not isinstance(placement, dict) or set(placement) not in (
                    {"file", "canvas", "dx", "dy"}, {"file", "canvas_id", "dx", "dy"}):
                raise ValueError(f"{label}: provide file, canvas, dx and dy")
            canvas_key = "canvas" if "canvas" in placement else "canvas_id"
            for key in ("file", canvas_key):
                if not isinstance(placement[key], str) or not placement[key].strip():
                    raise ValueError(f"{label}: {key} must be non-empty text")
            for key in ("dx", "dy"):
                try:
                    finite = type(placement[key]) in (int, float) and math.isfinite(placement[key])
                except OverflowError:
                    finite = False
                if not finite:
                    raise ValueError(f"{label}: {key} must be a finite number in millimeters")
            source = (path.parent / placement["file"]).resolve()
            if source not in cache:
                cache[source] = read_project(source)
            canvas_id = select(inspect_project(cache[source])["canvases"], placement[canvas_key], "canvas", "title")
            groups[title].append((cache[source], canvas_id, placement["dx"], placement["dy"]))
    entries = combine_canvases(groups, layout["name"])
    refresh_cover(entries)
    return entries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("presets", help="Show the exact saved processing presets used for generated files")
    inspect = commands.add_parser("inspect", help="List native canvas/object names and IDs without production checks")
    inspect.add_argument("source", type=Path)
    validate = commands.add_parser("validate", help="Check every canvas and report native object and cut IDs")
    validate.add_argument("source", type=Path)
    for command, help_text in (
            ("repair", "Repair known native metadata problems while preserving processing settings"),
            ("defaults", "Repair native metadata and apply your saved cut, score and engraving defaults")):
        edit = commands.add_parser(command, help=help_text)
        edit.add_argument("source", type=Path)
        edit.add_argument("-o", "--output", required=True, type=Path)
    jig = commands.add_parser("jig", help="Keep the original outline and add a separate flip-jig canvas")
    jig.add_argument("source", type=Path)
    jig.add_argument("--canvas", required=True, help="Exact source canvas title or ID from inspect")
    jig.add_argument("--outline", required=True, help="Exact closed glove cut object name or ID from inspect")
    jig.add_argument("-o", "--output", required=True, type=Path)
    combine = commands.add_parser("combine", help="Assemble source canvases at the placements in a JSON layout")
    combine.add_argument("--layout", required=True, type=Path)
    combine.add_argument("-o", "--output", required=True, type=Path)
    append = commands.add_parser("append", help="Append source canvases while preserving the existing project and settings")
    append.add_argument("source", type=Path)
    append.add_argument("--from", dest="additions", required=True, type=Path)
    append.add_argument("--canvas", action="append", required=True, help="Source canvas title or ID, repeat for multiple canvases")
    append.add_argument("-o", "--output", required=True, type=Path)
    svg = commands.add_parser("import-svg", help="Import a laser SVG using a local project's processing settings")
    svg.add_argument("source", type=Path)
    svg.add_argument("--from", dest="template", type=Path, required=True)
    svg.add_argument("--name", required=True)
    svg.add_argument("--sheet", type=float, nargs=2, metavar=("WIDTH_MM", "HEIGHT_MM"))
    svg.add_argument("--device", default="MD2", help="Native device code (default: MD2, xTool S1)")
    svg.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "presets":
            defaults = xtool_presets.load_defaults()
            print(json.dumps({operation: {key: preset[key] for key in ("id", "name", "rawData")}
                              for operation, preset in defaults.items()}, ensure_ascii=False))
            return
        if hasattr(args, "output") and (args.output.exists() or args.output.is_symlink()):
            raise ValueError(f"Output already exists: {args.output}")
        if hasattr(args, "output"):
            sidecar = args.output.with_suffix(args.output.suffix + ".cloud.json")
            if sidecar.exists() or sidecar.is_symlink():
                raise ValueError(f"Output revision sidecar already exists: {sidecar}")
        extra = {}
        snapshot = None
        if args.command in {"jig", "repair", "defaults", "append"}:
            provenance = args.source.with_suffix(args.source.suffix + ".cloud.json")
            if provenance.exists():
                snapshot = json.loads(provenance.read_text())
                if not isinstance(snapshot, dict):
                    raise ValueError(f"Revision sidecar must contain a JSON object: {provenance}")
        if args.command == "import-svg":
            from xtool_svg import import_svg
            entries = import_svg(read_project(args.template), args.source, name=args.name, sheet=args.sheet, device=args.device)
        elif args.command == "combine":
            entries = combine_layout(args.layout)
        elif args.command in {"repair", "defaults"}:
            entries, changes = repair_project(read_archive(args.source))
            extra = {"source": str(args.source.resolve()), "repairs": changes}
            if args.command == "defaults":
                defaults = xtool_presets.load_defaults()
                entries = xtool_presets.apply_defaults(entries, defaults)
                extra["presets"] = {operation: {key: preset[key] for key in ("id", "name", "rawData")}
                                    for operation, preset in defaults.items()}
        else:
            entries = read_project(args.source)
            if args.command == "inspect":
                print(json.dumps({"file": str(args.source.resolve()), "check": "structure only", **inspect_project(entries)}, ensure_ascii=False))
                return
            if args.command == "append":
                additions = read_project(args.additions)
                canvases = inspect_project(additions)["canvases"]
                groups = {}
                for value in args.canvas:
                    canvas_id = select(canvases, value, "canvas", "title")
                    title = next(canvas['title'] for canvas in canvases if canvas['id'] == canvas_id)
                    if title in groups:
                        raise ValueError(f"Appended canvas titles must be unique: {title!r}")
                    groups[title] = [(additions, canvas_id, 0, 0)]
                entries = append_canvases(entries, groups)
            if args.command == "jig":
                canvas_id = select(inspect_project(entries)["canvases"], args.canvas, "canvas", "title")
                _, displays = load_canvas(entries, canvas_id)
                outline_id = select(displays, args.outline, "outline", "name")
                entries = xtool_presets.apply_defaults(entries)
                entries, canvas_id, measurements = add_flip_jig(entries, canvas_id, outline_id)
                extra = {"jig_canvas_id": canvas_id, "measurements": measurements}
        report = validate_processing_project(entries)
        report["native"] = check_native_project(entries)
        if args.command == "validate":
            source = args.source
        else:
            write_cloud_project(entries, args.output, snapshot)
            source = args.output
        print(json.dumps({"file": str(source.resolve()), **report, **extra}, ensure_ascii=False))
    except (ValueError, OSError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
