"""Assemble native xTool canvases without losing drawing or processing metadata."""

from copy import deepcopy
import json
from pathlib import PurePosixPath
from uuid import uuid4

from xtool_project import clone_project, encode, validate_project
from xtool_repair import repair_project


def load_canvas(entries, canvas_id):
    canvas = json.loads(entries[f"canvases/{canvas_id}.json"])
    displays = []
    for index in canvas["chunkLayout"]["chunkIndexes"]:
        path = f"canvases/{canvas_id}/displays-{index}.json"
        chunk = json.loads(entries[path])
        if chunk.get("canvasId") != canvas_id or chunk.get("chunkIndex") != index:
            raise ValueError(f"Invalid canvasId or chunkIndex in {path}")
        displays.extend(chunk["displays"])
    return canvas, displays


def flip_jig_roles(canvas, displays):
    """Read durable outline markers, with fallback for older canvas metadata."""
    label = f"Canvas {canvas.get('title', canvas.get('id', ''))!r}"
    info = canvas.get('extendInfo')
    if info is None:
        info = {}
    if not isinstance(info, dict):
        raise ValueError(f'{label}: extendInfo must be an object')
    roles = []
    for display in displays:
        custom = display.get('customData')
        if not isinstance(custom, dict) or 'xtoolConv' not in custom:
            continue
        namespace = custom['xtoolConv']
        if not isinstance(namespace, dict):
            raise ValueError(f"{label}, object {display['id']!r}: customData.xtoolConv must be an object")
        if 'flipJig' not in namespace:
            continue
        role = namespace['flipJig']
        if not isinstance(role, dict) or role.get('generatedOutlineId') != display['id']:
            raise ValueError(f"{label}, object {display['id']!r}: flip jig marker anchor differs from generatedOutlineId; copied metadata must be remapped")
        roles.append(role)
    if not roles:
        roles = info.get('flipJigs', [])
        if not isinstance(roles, list) or any(not isinstance(role, dict) for role in roles):
            raise ValueError(f'{label}: invalid flipJigs metadata')
        roles = list(roles)
        if 'flipJig' in info:
            if not isinstance(info['flipJig'], dict):
                raise ValueError(f'{label}: invalid flipJig metadata')
            roles.append(info['flipJig'])
    ids = {display['id'] for display in displays}
    used = set()
    for role in roles:
        # Historical replay records predate explicit generated cut roles.
        if 'generatedOutlineId' not in role and 'sourceCanvasId' in role and 'outlineId' in role:
            continue
        outline, arcs, inner = role.get('generatedOutlineId'), role.get('arcIds'), role.get('innerCutIds', [])
        if (not isinstance(outline, str) or outline not in ids or not isinstance(arcs, list)
                or any(not isinstance(i, str) for i in arcs)
                or len(set(arcs)) != len(arcs) or not set(arcs) <= ids
                or outline in arcs or ({outline} | set(arcs)) & used):
            raise ValueError(f'{label}: invalid or missing flip jig outline/arc IDs on current canvas')
        if (not isinstance(inner, list) or any(not isinstance(i, str) for i in inner)
                or len(set(inner)) != len(inner) or not set(inner) <= ids
                or set(inner) & ({outline} | set(arcs) | used)):
            raise ValueError(f'{label}: invalid or missing flip jig inner cut IDs on current canvas')
        mapping = role.get('displayIdMap', {})
        if (not isinstance(mapping, dict) or any(not isinstance(i, str) for i in mapping.values())
                or not set(mapping.values()) <= ids or len(set(mapping.values())) != len(mapping)
                or (role.get('outlineId') in mapping and mapping[role['outlineId']] != outline)):
            raise ValueError(f'{label}: invalid flip jig displayIdMap')
        used.update({outline} | set(arcs) | set(inner))
    return roles


def write_canvas(entries, canvas, displays):
    """Replace a canvas's drawing chunks, retaining the supplied canvas properties."""
    canvas = deepcopy(canvas)
    canvas_id = canvas["id"]
    prefix = f"canvases/{canvas_id}/displays-"
    for path in list(entries):
        if path.startswith(prefix) and path.endswith(".json"):
            del entries[path]
    canvas["chunkLayout"] = {"displayCount": len(displays), "chunkCount": 1, "chunkIndexes": [0]}
    entries[f"canvases/{canvas_id}.json"] = encode(canvas)
    entries[f"canvases/{canvas_id}/displays-0.json"] = encode({
        "canvasId": canvas_id, "chunkIndex": 0, "displays": displays,
    })


def _remap(value, mapping):
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_remap(item, mapping) for item in value]
    if isinstance(value, dict):
        return {mapping.get(key, key): item if key in {"text", "name", "title", "groupName"}
                else _remap(item, mapping) for key, item in value.items()}
    return value


def _drawing_ids(canvas, displays):
    mapping = {canvas["id"]: str(uuid4())}
    for display in displays:
        for item in [display, *display.get("charJSONs", [])]:
            for key in ("id", "sourceId", "groupTag"):
                if item.get(key):
                    mapping.setdefault(item[key], str(uuid4()))
            for group in item.get("groupTags", []):
                mapping.setdefault(group, str(uuid4()))
    for group in canvas.get("groupData", {}):
        mapping.setdefault(group, str(uuid4()))
    return mapping


def clone_canvas(entries, canvas_id, title):
    """Add an independent drawing/processing copy after the source and return its ID."""
    project = json.loads(entries["project.json"])
    if canvas_id not in project["modules"]["canvases"]:
        raise ValueError(f"Canvas {canvas_id} is not registered in project.json")
    canvas, displays = load_canvas(entries, canvas_id)
    flip_jig_roles(canvas, displays)
    mapping = _drawing_ids(canvas, displays)
    new_id = mapping[canvas_id]
    profiles_document = json.loads(entries['profiles.json'])
    profiles = profiles_document['profiles']
    devices = {}
    for device_id in project["modules"]["devices"]:
        path = f"devices/device-{device_id}.json"
        device = json.loads(entries[path])
        processing = deepcopy(device["processing"][canvas_id])
        device["processing"][new_id] = processing
        valid_ids = {display["id"] for display in displays}
        for mode_name, mode in processing["modes"].items():
            local_mapping = dict(mapping)
            embedded = mode.get('profiles', {})
            profile_ids = set(mode.get('profileRefs', [])) | set(embedded)
            for binding in mode["bindings"]:
                binding["displayIds"] = [identity for identity in binding["displayIds"] if identity in valid_ids]
                profile_ids.add(binding['baseProfileId'])
                local_mapping.setdefault(binding["bindingId"], "binding:" + str(uuid4()))
            for patch_id, patch in mode["patches"].items():
                profile_ids.add(patch['profileId'])
                local_mapping.setdefault(patch_id, "patch:" + str(uuid4()))
            for profile_id in profile_ids:
                profile = embedded.get(profile_id, profiles.get(profile_id))
                if profile is None:
                    raise ValueError(f'Cannot clone missing profile {profile_id!r}')
                if profile_id in embedded and profiles.get(profile_id, profile) != profile:
                    raise ValueError(f'Conflicting embedded and shared profile {profile_id!r}')
                cloned_id = 'profile:' + str(uuid4())
                local_mapping[profile_id] = cloned_id
                profiles[cloned_id] = {**profile, 'id': cloned_id}
            processing['modes'][mode_name] = _remap(mode, local_mapping)
        devices[path] = device
    cloned = _remap(canvas, mapping)
    cloned["title"] = title
    write_canvas(entries, cloned, _remap(displays, mapping))
    for path, device in devices.items():
        device["processing"][new_id] = _remap(device["processing"][new_id], mapping)
        entries[path] = encode(device)
    entries['profiles.json'] = encode(profiles_document)
    ids = project["modules"]["canvases"]
    ids.insert(ids.index(canvas_id) + 1, new_id)
    entries["project.json"] = encode(project)
    return new_id


def _translate(display, dx, dy):
    # Saved text glyphs already contain canvas-space transforms.
    for item in [display, *display.get("charJSONs", [])]:
        for key in ("x", "offsetX", "graphicX"):
            if key in item:
                item[key] += dx
        for key in ("y", "offsetY", "graphicY"):
            if key in item:
                item[key] += dy
        item["transform"][4] += dx
        item["transform"][5] += dy


def _copy_geometry(entries, canvas, displays, destination, vectors):
    for display in displays:
        for item in [display, *display.get("charJSONs", [])]:
            reference = item.pop("vectorRef", None)
            if reference:
                if reference["bucketType"] != "svg" or reference["originalField"] != "dPath":
                    raise ValueError(f"Unsupported vector reference: {reference}")
                item["dPath"] = vectors[reference["vectorHash"]]
    # Copy only resources actually referenced by this canvas, under unique paths.
    resource_paths = {}
    def collect(value):
        if isinstance(value, str) and value in entries and value.startswith("resources/"):
            if value not in resource_paths:
                target = f"resources/{uuid4()}/{PurePosixPath(value).name}"
                destination[target] = entries[value]
                resource_paths[value] = target
        elif isinstance(value, dict):
            for key, item in value.items():
                if key not in {"text", "name", "title", "groupName"}:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
    collect(canvas)
    collect(displays)
    return _remap(canvas, resource_paths), _remap(displays, resource_paths)


def combine_canvases(groups, name):
    """Build a project from {title: [(entries, source_canvas_id, dx_mm, dy_mm), ...]}.

    Each output canvas retains native text, groups, layers and per-object parameters.
    Sources in one output canvas must use the same device and canvas-wide processing
    settings. Different per-object profiles and patches remain independent.
    """
    if not groups or any(not sources for sources in groups.values()):
        raise ValueError("Every output canvas needs at least one source canvas")
    base = next(iter(groups.values()))[0][0]
    result = clone_project(base, name)
    project = json.loads(result["project.json"])
    devices = {}
    for device_id in project["modules"]["devices"]:
        device = json.loads(result[f"devices/device-{device_id}.json"])
        device["processing"] = {}
        devices[device_id] = device
    for path in list(result):
        if path.startswith(("canvases/", "vectors/", "resources/")):
            del result[path]
    project.pop("cover", None)
    project["modules"]["canvases"] = []
    profiles = {}
    source_cache = {}
    canvas_cache = {}
    for title, sources in groups.items():
        output_id = str(uuid4())
        output_canvas = None
        output_displays = []
        for entries, source_id, dx, dy in sources:
            key = id(entries)
            if key not in source_cache:
                source_project = json.loads(entries["project.json"])
                vectors = {}
                for path, data in entries.items():
                    if path.startswith("vectors/svg/data-") and path.endswith(".json"):
                        vectors.update(json.loads(data)["entries"])
                source_cache[key] = (source_project, json.loads(entries["profiles.json"])["profiles"],
                    {device_id: json.loads(entries[f"devices/device-{device_id}.json"])
                     for device_id in source_project["modules"]["devices"]}, vectors)
            source_project, source_profiles, source_devices_data, vectors = source_cache[key]
            source_profiles = dict(source_profiles)
            if (source_project["modules"]["devices"] != project["modules"]["devices"]
                    or source_project["activeDeviceId"] != project["activeDeviceId"]):
                raise ValueError("Cannot combine canvases with different devices")
            if source_id not in source_project["modules"]["canvases"]:
                raise ValueError(f"Canvas {source_id} is not registered in its source project")
            if (key, source_id) not in canvas_cache:
                canvas_cache[key, source_id] = load_canvas(entries, source_id)
            canvas, displays = deepcopy(canvas_cache[key, source_id])
            roles = flip_jig_roles(canvas, displays)
            drawings = {display['id']: display for display in displays}
            for role in roles:
                if 'generatedOutlineId' in role:
                    outline = drawings[role['generatedOutlineId']]
                    if outline.get('customData') is None:
                        outline['customData'] = {}
                    if not isinstance(outline['customData'], dict):
                        raise ValueError(f"Object {outline['id']!r}: customData must be an object to preserve flip jig roles")
                    outline.setdefault('customData', {}).setdefault('xtoolConv', {})['flipJig'] = {
                        key: role[key] for key in ('generatedOutlineId', 'arcIds', 'innerCutIds') if key in role
                    }
            if canvas.get('extendInfo') is not None:
                canvas['extendInfo'].pop('flipJig', None)
                canvas['extendInfo'].pop('flipJigs', None)
            batch_data = canvas.get("batchData")
            if batch_data is not None and batch_data.get("bindings"):
                raise ValueError("Combining variable-data canvas bindings is not supported")
            mapping = _drawing_ids(canvas, displays)
            mapping[source_id] = output_id
            source_devices = {}
            for device_id, device in devices.items():
                source_device = source_devices_data[device_id]
                if {k: v for k, v in source_device.items() if k != "processing"} != {
                        k: v for k, v in device.items() if k != "processing"}:
                    raise ValueError(f"Device configuration differs for {device_id}")
                processing = deepcopy(source_device["processing"][source_id])
                source_devices[device_id] = processing
                valid_ids = {display["id"] for display in displays}
                for mode in processing["modes"].values():
                    embedded = mode.pop("profiles", {})
                    for profile_id, profile in embedded.items():
                        if source_profiles.get(profile_id, profile) != profile:
                            raise ValueError(f"Conflicting embedded and shared profile {profile_id}")
                        source_profiles.setdefault(profile_id, profile)
                    mode.setdefault("profileRefs", list(embedded))
                    mode.setdefault("patches", {})
                    mode.setdefault("bindings", [])
                    profile_ids = set(mode["profileRefs"]) | set(embedded)
                    mode["ignoredDisplayIds"] = [identity for identity in mode.get("ignoredDisplayIds", []) if identity in valid_ids]
                    for binding in mode["bindings"]:
                        binding["displayIds"] = [identity for identity in binding["displayIds"] if identity in valid_ids]
                        profile_ids.add(binding["baseProfileId"])
                        mapping.setdefault(binding["bindingId"], "binding:" + str(uuid4()))
                    for patch_id, patch in mode["patches"].items():
                        profile_ids.add(patch["profileId"])
                        mapping.setdefault(patch_id, "patch:" + str(uuid4()))
                    for profile_id in profile_ids:
                        mapping.setdefault(profile_id, "profile:" + str(uuid4()))
            for old_id, new_id in mapping.items():
                if old_id in source_profiles:
                    profiles[new_id] = _remap(source_profiles[old_id], mapping)
            canvas, displays = _copy_geometry(entries, canvas, displays, result, vectors)
            canvas = _remap(canvas, mapping)
            displays = _remap(displays, mapping)
            source_hidden = canvas.get("hidden", False)
            offset = max([d.get("zOrder", 0) for d in output_displays], default=0)
            for group in canvas.get("groupData", {}).values():
                if "zOrder" in group:
                    group["zOrder"] += offset
            if output_canvas is None:
                output_canvas = canvas
                output_canvas.update(id=output_id, title=title, hidden=False)
            else:
                for color, layer in canvas.get("layerData", {}).items():
                    prior = output_canvas.setdefault("layerData", {}).get(color)
                    if prior and (prior.get("order") != layer.get("order")
                                  or prior.get("visible", True) != layer.get("visible", True)):
                        raise ValueError(f"Conflicting order or visibility for layer {color} in {title}")
                    output_canvas["layerData"].setdefault(color, layer)
                output_canvas.setdefault("groupData", {}).update(canvas.get("groupData", {}))
                source_map = (canvas.get("extendInfo") or {}).get("displayProcessConfigMap")
                if source_map:
                    if output_canvas.get("extendInfo") is None:
                        output_canvas["extendInfo"] = {}
                    if output_canvas["extendInfo"].get("displayProcessConfigMap") is None:
                        output_canvas["extendInfo"]["displayProcessConfigMap"] = {}
                    output_canvas["extendInfo"]["displayProcessConfigMap"].update(source_map)
            for display in displays:
                if source_hidden:
                    display["visible"] = False
                if "zOrder" in display:
                    display["zOrder"] += offset
                _translate(display, dx, dy)
            output_displays.extend(displays)
            for device_id, processing in source_devices.items():
                imported = _remap(processing, mapping)
                target = devices[device_id]["processing"].get(output_id)
                if target is None:
                    devices[device_id]["processing"][output_id] = imported
                    continue
                if target["activeMode"] != imported["activeMode"] or set(target["modes"]) != set(imported["modes"]):
                    raise ValueError(f"Processing modes differ in {title}")
                for mode_name, mode in imported["modes"].items():
                    existing = target["modes"][mode_name]
                    shared = {"bindings", "patches", "profileRefs", "ignoredDisplayIds"}
                    if {k: v for k, v in mode.items() if k not in shared} != {
                            k: v for k, v in existing.items() if k not in shared}:
                        raise ValueError(f"Canvas-wide processing settings differ in {title} ({mode_name})")
                    existing["bindings"].extend(mode["bindings"])
                    existing["patches"].update(mode["patches"])
                    existing["profileRefs"].extend(mode["profileRefs"])
                    existing.setdefault("ignoredDisplayIds", []).extend(mode.get("ignoredDisplayIds", []))
        write_canvas(result, output_canvas, output_displays)
        project["modules"]["canvases"].append(output_id)
    project["activeCanvasId"] = project["modules"]["canvases"][0]
    result["project.json"] = encode(project)
    result["profiles.json"] = encode({"profiles": profiles})
    for device_id, device in devices.items():
        result[f"devices/device-{device_id}.json"] = encode(device)
    # Different source modes may originally share IDs. Keep each output context
    # independent so Studio's global patch deduplication cannot join them later.
    return repair_project(result)[0]


def append_canvases(entries, groups):
    """Return a project with new canvases appended, preserving existing entries.

    groups uses combine_canvases' {title: [(source_entries, canvas_id, dx, dy)]}
    format. Only additions are copied/remapped/repaired. Existing canvas bytes,
    project identity, active canvas, cover, profiles and processing are retained.
    All sources must share the base project's devices and device configuration.
    Neither the base nor source mappings are mutated. Validate native compatibility
    before publishing the returned project.
    """
    validate_project(entries)
    project = json.loads(entries['project.json'])
    additions = combine_canvases(groups, project.get('projectName', ''))
    added_project = json.loads(additions['project.json'])
    if (added_project['modules']['devices'] != project['modules']['devices']
            or added_project['activeDeviceId'] != project['activeDeviceId']):
        raise ValueError('Cannot append canvases with different devices')
    result = dict(entries)
    for device_id in project['modules']['devices']:
        path = f'devices/device-{device_id}.json'
        device = json.loads(entries[path])
        added_device = json.loads(additions[path])
        if {k: v for k, v in device.items() if k != 'processing'} != {
                k: v for k, v in added_device.items() if k != 'processing'}:
            raise ValueError(f'Device configuration differs for {device_id}')
        if device['processing'].keys() & added_device['processing'].keys():
            raise ValueError('Appended canvas IDs collide with existing processing')
        device['processing'].update(added_device['processing'])
        result[path] = encode(device)
    profiles = json.loads(entries['profiles.json'])
    added_profiles = json.loads(additions['profiles.json'])['profiles']
    if profiles['profiles'].keys() & added_profiles.keys():
        raise ValueError('Appended profile IDs collide with existing profiles')
    profiles['profiles'].update(added_profiles)
    result['profiles.json'] = encode(profiles)
    for path, data in additions.items():
        if path.startswith(('canvases/', 'resources/')):
            if path in result:
                raise ValueError(f'Appended archive path already exists: {path}')
            result[path] = data
    project['modules']['canvases'].extend(added_project['modules']['canvases'])
    result['project.json'] = encode(project)
    validate_project(result)
    return result


def replace_canvases(entries, replacements, *, remove=()):
    """Replace {destination_id: (source_entries, source_canvas_id)} and remove IDs.

    Keep the destination project identity, canvas titles/order/visibility and active
    canvas. Unselected canvas bytes and processing stay untouched. Replacement
    artwork and processing come from the sources, with fresh object/profile IDs.
    Removal must be explicit and cannot include a replacement or the active canvas.
    Inputs are not mutated. Validate native compatibility before publishing.
    """
    validate_project(entries)
    project = json.loads(entries['project.json'])
    canvas_ids = project['modules']['canvases']
    removed = set(remove)
    unknown = (set(replacements) | removed) - set(canvas_ids)
    if unknown:
        raise ValueError(f'Canvas IDs are not registered in the destination: {sorted(unknown)}')
    if set(replacements) & removed:
        raise ValueError('Cannot replace and remove the same canvas')
    if project['activeCanvasId'] in removed:
        raise ValueError('Cannot remove the active canvas')
    groups = {target: [(source, source_id, 0, 0)] for target, (source, source_id) in replacements.items()}
    result = append_canvases(entries, groups) if groups else dict(entries)
    added_ids = json.loads(result['project.json'])['modules']['canvases'][len(canvas_ids):]
    mapping = dict(zip(added_ids, replacements))
    replacement_drawings = {}
    for added, target in mapping.items():
        canvas, displays = load_canvas(result, added)
        original = json.loads(entries[f'canvases/{target}.json'])
        canvas = _remap(canvas, {added: target})
        for key in ('title', 'hidden'):
            if key in original:
                canvas[key] = original[key]
            else:
                canvas.pop(key, None)
        replacement_drawings[target] = (canvas, _remap(displays, {added: target}))
    for canvas_id in removed | set(replacements) | set(added_ids):
        for path in list(result):
            if path == f'canvases/{canvas_id}.json' or path.startswith(f'canvases/{canvas_id}/'):
                del result[path]
    for canvas, displays in replacement_drawings.values():
        write_canvas(result, canvas, displays)
    for device_id in project['modules']['devices']:
        path = f'devices/device-{device_id}.json'
        device = json.loads(result[path])
        for added, target in mapping.items():
            device['processing'][target] = _remap(device['processing'].pop(added), {added: target})
        for canvas_id in removed:
            device['processing'].pop(canvas_id)
        result[path] = encode(device)
    project['modules']['canvases'] = [canvas_id for canvas_id in canvas_ids if canvas_id not in removed]
    result['project.json'] = encode(project)
    validate_project(result)
    return result
