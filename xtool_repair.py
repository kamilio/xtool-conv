"""Repair unambiguous native metadata without changing artwork or laser settings."""

import hashlib
import json
from collections import defaultdict
from pathlib import PurePosixPath
from uuid import uuid4

from xtool_project import encode


def repair_project(entries):
    """Return independent entries and a list of repairs, leaving input untouched.

    This repairs container metadata, shared processing IDs and copied jig markers
    with complete native sourceId links, not missing artwork or settings. Callers
    must validate the result before writing or publishing.
    Dangling patch references remain unchanged so an explicitly requested defaults
    operation can replace them before final validation.
    """
    result = dict(entries)
    changes = []

    def read(name):
        if name not in result:
            raise ValueError(f'Missing project file: {name}')
        try:
            value = json.loads(result[name])
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError(f'Invalid JSON in {name}: {error}') from None
        if not isinstance(value, dict):
            raise ValueError(f'{name}: expected a JSON object')
        return value

    project = read('project.json')
    if not isinstance(project.get('schemaMeta', {}), dict):
        raise ValueError('project.json: schemaMeta must be an object')
    if project.get('schemaMeta', {}).get('format') != 'directory':
        raise ValueError('Expected a current directory-format .xs project')
    modules = project.get('modules')
    if not isinstance(modules, dict):
        raise ValueError('project.json: modules must be an object')
    for key in ('canvases', 'devices'):
        if (not isinstance(modules.get(key), list) or not modules[key]
                or any(not isinstance(identity, str) or not identity for identity in modules[key])):
            raise ValueError(f'project.json: modules.{key} must list non-empty IDs')
    profiles_document = read('profiles.json')
    profiles = profiles_document.get('profiles')
    if not isinstance(profiles, dict):
        raise ValueError('profiles.json: profiles must be an object')
    for identity, profile in profiles.items():
        if not isinstance(profile, dict):
            raise ValueError(f'profiles.json: profiles[{identity!r}] must be an object')
        if not isinstance(profile.get('values', {}), dict):
            raise ValueError(f'profiles.json: profiles[{identity!r}].values must be an object')
    svg_references = set()
    for canvas_id in project['modules']['canvases']:
        name = f'canvases/{canvas_id}.json'
        canvas = read(name)
        if canvas.get('id') != canvas_id:
            raise ValueError(f'{name}: conflicting canvas ownership')
        layout = canvas.get('chunkLayout', {})
        if not isinstance(layout, dict):
            raise ValueError(f'{name}: chunkLayout must be an object')
        indexes = layout.get('chunkIndexes')
        if (not isinstance(indexes, list) or any(type(i) is not int or i < 0 for i in indexes)
                or len(indexes) != len(set(indexes))):
            raise ValueError(f'{name}: invalid declared chunkIndexes')
        declared = {f'canvases/{canvas_id}/displays-{i}.json' for i in indexes}
        actual = {n for n in result if n.startswith(f'canvases/{canvas_id}/displays-') and n.endswith('.json')}
        if declared != actual:
            raise ValueError(f'{name}: missing or unlisted drawing chunks; cannot infer their layout')
        count = 0
        canvas_chunks = {}
        for index in indexes:
            chunk_name = f'canvases/{canvas_id}/displays-{index}.json'
            chunk = read(chunk_name)
            canvas_chunks[chunk_name] = chunk
            changed = False
            for key, value in [('canvasId', canvas_id), ('chunkIndex', index)]:
                if key not in chunk:
                    chunk[key] = value
                    changes.append(f'{chunk_name}: restored {key}={value}')
                    changed = True
                elif chunk[key] != value or (key == 'chunkIndex' and type(chunk[key]) is not int):
                    raise ValueError(f'{chunk_name}: conflicting explicit {key}={chunk[key]!r}')
            if not isinstance(chunk.get('displays'), list):
                raise ValueError(f'{chunk_name}: displays must be a list')
            count += len(chunk['displays'])
            for display_index, display in enumerate(chunk['displays']):
                field = f'displays[{display_index}]'
                if not isinstance(display, dict):
                    raise ValueError(f'{chunk_name}: {field} must be an object')
                glyphs = display.get('charJSONs', [])
                if not isinstance(glyphs, list):
                    raise ValueError(f'{chunk_name}: {field}.charJSONs must be a list')
                for glyph_index, glyph in enumerate(glyphs):
                    if not isinstance(glyph, dict):
                        raise ValueError(f'{chunk_name}: {field}.charJSONs[{glyph_index}] must be an object')
                for item in [display, *glyphs]:
                    ref = item.get('vectorRef')
                    if ref is not None and not isinstance(ref, dict):
                        raise ValueError(f'{chunk_name}: {field} vectorRef must be an object')
                    if ref and ref.get('bucketType') == 'svg':
                        identity = ref.get('vectorHash')
                        if not isinstance(identity, str) or not identity:
                            raise ValueError(f'{chunk_name}: {field} vectorRef.vectorHash must be a non-empty string')
                        svg_references.add(identity)
            if changed:
                result[chunk_name] = encode(chunk)
        copies = defaultdict(list)
        for chunk in canvas_chunks.values():
            for display in chunk['displays']:
                if isinstance(display.get('sourceId'), str):
                    copies[display['sourceId']].append(display.get('id'))
        for chunk_name, chunk in canvas_chunks.items():
            changed = False
            for display in chunk['displays']:
                custom = display.get('customData')
                namespace = custom.get('xtoolConv') if isinstance(custom, dict) else None
                if not isinstance(namespace, dict) or 'flipJig' not in namespace:
                    continue
                marker = namespace['flipJig']
                context = f"{chunk_name}: copied flip jig marker on object {display.get('id')!r}"
                if (not isinstance(marker, dict) or not isinstance(marker.get('generatedOutlineId'), str)
                        or not marker['generatedOutlineId']):
                    raise ValueError(f'{context} has no valid generatedOutlineId')
                old_outline = marker['generatedOutlineId']
                if old_outline == display.get('id'):
                    continue
                if display.get('sourceId') != old_outline:
                    raise ValueError(f'{context}: sourceId contradicts the old generatedOutlineId')
                arcs, inner = marker.get('arcIds'), marker.get('innerCutIds', [])
                for field, identities in [('arcIds', arcs), ('innerCutIds', inner)]:
                    if not isinstance(identities, list) or any(not isinstance(i, str) or not i for i in identities):
                        raise ValueError(f'{context}: {field} must be a list of non-empty IDs')
                role_ids = [old_outline, *arcs, *inner]
                if len(set(role_ids)) != len(role_ids):
                    raise ValueError(f'{context}: cut role IDs contradict one another')
                drawing_map = marker.get('displayIdMap', {})
                if (not isinstance(drawing_map, dict)
                        or any(not isinstance(i, str) or not i for i in drawing_map.values())
                        or len(set(drawing_map.values())) != len(drawing_map)):
                    raise ValueError(f'{context}: displayIdMap targets must be non-empty IDs')
                references = set(role_ids) | set(drawing_map.values())
                mapped = {}
                for identity in sorted(references):
                    candidates = copies.get(identity, [])
                    if len(candidates) != 1:
                        raise ValueError(f'{context}: sourceId {identity!r} has {len(candidates)} candidates on this canvas; exactly one is required')
                    target = candidates[0]
                    if not isinstance(target, str) or not target:
                        raise ValueError(f'{context}: sourceId {identity!r} maps to an invalid display ID')
                    mapped[identity] = target
                if mapped[old_outline] != display.get('id') or len(set(mapped.values())) != len(mapped):
                    raise ValueError(f'{context}: sourceId links do not give a one-to-one mapping to this anchor')
                namespace['flipJig'] = {'generatedOutlineId': mapped[old_outline],
                                        'arcIds': [mapped[identity] for identity in arcs]}
                if 'innerCutIds' in marker:
                    namespace['flipJig']['innerCutIds'] = [mapped[identity] for identity in inner]
                changes.append(f'{context}: remapped {len(mapped)} native sourceId links and removed stale replay data')
                changed = True
            if changed:
                result[chunk_name] = encode(chunk)
        canvas_changed = False
        for key, value in [('displayCount', count), ('chunkCount', len(indexes))]:
            if layout.get(key) != value:
                layout[key] = value
                changes.append(f'{name}: corrected {key}={value}')
                canvas_changed = True
        if canvas_changed:
            result[name] = encode(canvas)

    svg = {}
    for name in result:
        path = PurePosixPath(name)
        if len(path.parts) != 3 or path.parts[:2] != ('vectors', 'svg') or not path.name.startswith('data-') or path.suffix != '.json':
            continue
        data = read(name)
        if data.get('bucketType') != 'svg':
            raise ValueError(f'{name}: conflicting SVG bucket ownership')
        if not isinstance(data.get('entries'), dict):
            raise ValueError(f'{name}: entries must be an object')
        for identity, geometry in data['entries'].items():
            if identity in svg and svg[identity] != geometry:
                raise ValueError(f'{name}: conflicting vector geometry for {identity!r}')
            svg[identity] = geometry
    for identity in svg_references:
        if not isinstance(svg.get(identity), str) or not svg[identity]:
            raise ValueError(f'Missing referenced SVG geometry: {identity!r}')
    index_name = 'vectors/svg/index.json'
    if svg and index_name not in result:
        for identity, geometry in svg.items():
            if not isinstance(geometry, str) or hashlib.sha256(geometry.encode()).hexdigest() != identity:
                raise ValueError(f'Cannot reconstruct SVG index: geometry hash mismatch for {identity!r}')
        result[index_name] = encode({'bucketType': 'svg', 'version': '1.0', 'entryCount': len(svg),
            'entries': {identity: {'hash': identity, 'size': len(geometry.encode())} for identity, geometry in svg.items()}})
        changes.append(f'{index_name}: rebuilt index for {len(svg)} intact SVG vectors')

    profiles_changed = False
    for device_id in project['modules']['devices']:
        name = f'devices/device-{device_id}.json'
        device = read(name)
        if not isinstance(device.get('processing'), dict):
            raise ValueError(f'{name}: processing must be an object')
        seen_profiles, seen_patches, seen_bindings = set(), {}, set()
        changed = False
        for canvas_id, processing in device['processing'].items():
            if not isinstance(processing, dict):
                raise ValueError(f'{name}: processing[{canvas_id!r}] must be an object')
            if not isinstance(processing.get('modes'), dict):
                raise ValueError(f'{name}: processing[{canvas_id!r}].modes must be an object')
            for mode_name, mode in processing['modes'].items():
                context = f'{name}: processing[{canvas_id!r}].modes[{mode_name!r}]'
                if not isinstance(mode, dict):
                    raise ValueError(f'{context} must be an object')
                if not isinstance(mode.get('patches', {}), dict):
                    raise ValueError(f'{context}.patches must be an object')
                if not isinstance(mode.get('bindings', []), list):
                    raise ValueError(f'{context}.bindings must be a list')
                embedded = mode.get('profiles', {})
                if not isinstance(embedded, dict):
                    raise ValueError(f'{context}.profiles must be an object')
                profile_refs = mode.get('profileRefs', [])
                if not isinstance(profile_refs, list) or any(not isinstance(i, str) for i in profile_refs):
                    raise ValueError(f'{context}.profileRefs must be a list of IDs')
                referenced_profiles = set(profile_refs) | set(embedded)
                profile_map, patch_map, binding_map = {}, {}, {}
                for patch_id, patch in mode.get('patches', {}).items():
                    if not isinstance(patch, dict):
                        raise ValueError(f'{context}.patches[{patch_id!r}] must be an object')
                    if not isinstance(patch.get('overrides', {}), dict):
                        raise ValueError(f'{context}.patches[{patch_id!r}].overrides must be an object')
                    if not isinstance(patch.get('profileId'), str):
                        raise ValueError(f'{context}.patches[{patch_id!r}].profileId must be an ID')
                    referenced_profiles.add(patch['profileId'])
                    if patch.get('id') != patch_id:
                        raise ValueError(f'{name}: patch {patch_id!r} has conflicting explicit id')
                    if patch_id in seen_patches:
                        if seen_patches[patch_id] != patch:
                            raise ValueError(f'{name}: conflicting definitions of shared patch {patch_id!r}')
                        patch_map[patch_id] = 'patch:' + str(uuid4())
                    else:
                        seen_patches[patch_id] = patch
                local_ids = set()
                for binding_index, binding in enumerate(mode.get('bindings', [])):
                    field = f'{context}.bindings[{binding_index}]'
                    if not isinstance(binding, dict):
                        raise ValueError(f'{field} must be an object')
                    identity = binding.get('bindingId')
                    if not isinstance(identity, str) or not identity:
                        raise ValueError(f'{field}.bindingId must be a non-empty string')
                    for key in ('patchIds', 'displayIds'):
                        values = binding.get(key, [])
                        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                            raise ValueError(f'{field}.{key} must be a list of IDs')
                    if binding.get('shadowOf') is not None and not isinstance(binding['shadowOf'], str):
                        raise ValueError(f'{field}.shadowOf must be an ID')
                    if not isinstance(binding.get('baseProfileId'), str):
                        raise ValueError(f'{field}.baseProfileId must be an ID')
                    referenced_profiles.add(binding['baseProfileId'])
                    if identity in local_ids:
                        raise ValueError(f'{name}: duplicate binding ID {identity!r} inside {canvas_id}/{mode_name}')
                    local_ids.add(identity)
                    if binding.get('canvasId') != canvas_id or binding.get('mode') != mode_name:
                        raise ValueError(f'{name}: binding {identity!r} has conflicting canvas/mode ownership')
                    if identity in seen_bindings:
                        binding_map[identity] = 'binding:' + str(uuid4())
                    else:
                        seen_bindings.add(identity)
                for profile_id in referenced_profiles:
                    profile = embedded.get(profile_id, profiles.get(profile_id))
                    if profile is None:
                        # Missing settings remain an error for final validation.
                        continue
                    if not isinstance(profile, dict) or profile.get('id') != profile_id:
                        raise ValueError(f'{context}: profile {profile_id!r} has invalid or conflicting ownership')
                    if profile_id in embedded and profiles.get(profile_id, profile) != profile:
                        raise ValueError(f'{context}: conflicting embedded and shared profile {profile_id!r}')
                    if profile_id in seen_profiles:
                        new_id = 'profile:' + str(uuid4())
                        profile_map[profile_id] = new_id
                        profiles[new_id] = {**profile, 'id': new_id}
                        profiles_changed = True
                    else:
                        seen_profiles.add(profile_id)
                if not profile_map and not patch_map and not binding_map:
                    continue
                if 'profileRefs' in mode:
                    mode['profileRefs'] = [profile_map.get(identity, identity) for identity in profile_refs]
                if 'profiles' in mode:
                    mode['profiles'] = {profile_map.get(identity, identity): {
                        **profile, 'id': profile_map.get(identity, identity)
                    } for identity, profile in embedded.items()}
                mode['patches'] = {patch_map.get(identity, identity): {
                    **patch, 'id': patch_map.get(identity, identity),
                    'profileId': profile_map.get(patch['profileId'], patch['profileId'])
                } for identity, patch in mode.get('patches', {}).items()}
                for binding in mode.get('bindings', []):
                    binding['bindingId'] = binding_map.get(binding['bindingId'], binding['bindingId'])
                    binding['baseProfileId'] = profile_map.get(binding['baseProfileId'], binding['baseProfileId'])
                    if 'patchIds' in binding:
                        binding['patchIds'] = [patch_map.get(identity, identity) for identity in binding['patchIds']]
                    if 'shadowOf' in binding:
                        binding['shadowOf'] = binding_map.get(binding['shadowOf'], binding['shadowOf'])
                changes.append(f'{name}: separated {len(profile_map)} shared profile IDs, {len(patch_map)} shared patch IDs and {len(binding_map)} shared binding IDs in {canvas_id}/{mode_name}')
                changed = True
        if changed:
            result[name] = encode(device)
    if profiles_changed:
        result['profiles.json'] = encode(profiles_document)
    return result, changes
