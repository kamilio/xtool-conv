"""Import path-only laser SVGs using a native project's processing settings."""

from copy import deepcopy
import json
import math
from pathlib import Path
import re
from uuid import uuid4
import xml.etree.ElementTree as ET

import numpy as np
from svgpathtools.parser import parse_transform

from xtool_canvas import load_canvas
from xtool_conv import vector_path, visible
from xtool_project import clone_project, encode, refresh_cover, validate_project
from xtool_repair import repair_project


NUMBER = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'


def _length(value):
    match = re.fullmatch(rf'\s*({NUMBER})\s*(mm|cm|in|px)?\s*', value or '')
    if not match:
        raise ValueError('SVG width and height must use mm, cm, in, px or unitless pixels')
    result = float(match[1]) * {'mm': 1, 'cm': 10, 'in': 25.4, 'px': 25.4 / 96, None: 25.4 / 96}[match[2]]
    if not math.isfinite(result) or result <= 0:
        raise ValueError('SVG dimensions must be finite and positive')
    return result


def _transform(value):
    counts = {'matrix': (6,), 'translate': (1, 2), 'scale': (1, 2), 'rotate': (1, 3), 'skewX': (1,), 'skewY': (1,)}
    remainder = value
    for match in re.finditer(r'([A-Za-z]+)\s*\(([^()]*)\)', value):
        if match[1] not in counts or len(re.findall(NUMBER, match[2])) not in counts[match[1]]:
            raise ValueError('Unsupported SVG transform')
        if re.sub(NUMBER, '', match[2]).strip(' ,\t\r\n'):
            raise ValueError('Invalid SVG transform')
        remainder = remainder.replace(match[0], '', 1)
    if remainder.strip(' ,\t\r\n'):
        raise ValueError('Unsupported SVG transform')
    matrix = parse_transform(value)
    if not np.isfinite(matrix).all() or abs(np.linalg.det(matrix)) < 1e-15:
        raise ValueError('SVG transform must be finite and non-collapsed')
    return matrix


def _artwork(source, sheet):
    try:
        root = ET.parse(source).getroot()
    except ET.ParseError as error:
        raise ValueError(f'Invalid SVG: {error}') from None
    if root.tag.split('}')[-1] != 'svg':
        raise ValueError('Expected an SVG document')
    width, height = _length(root.get('width')), _length(root.get('height'))
    sheet = (width, height) if sheet is None else tuple(sheet)
    if len(sheet) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in sheet):
        raise ValueError('Sheet dimensions must be two finite positive millimeter values')
    if width > sheet[0] + 1e-6 or height > sheet[1] + 1e-6:
        raise ValueError('SVG canvas does not fit the sheet at its original scale')
    box = [0, 0, width * 96 / 25.4, height * 96 / 25.4]
    if 'viewBox' in root.attrib:
        try:
            box = [float(v) for v in re.split(r'[\s,]+', root.get('viewBox').strip())]
        except ValueError:
            raise ValueError('Invalid SVG viewBox') from None
    if len(box) != 4 or not all(math.isfinite(v) for v in box) or min(box[2:]) <= 0:
        raise ValueError('Invalid SVG viewBox')
    sx, sy = width / box[2], height / box[3]
    aspect = root.get('preserveAspectRatio', 'xMidYMid meet').strip()
    if aspect in ('xMidYMid', 'xMidYMid meet'):
        sx = sy = min(sx, sy)
    elif aspect != 'none':
        raise ValueError('Supported preserveAspectRatio values: xMidYMid meet, none')
    matrix = np.array([[sx, 0, (sheet[0] - box[2] * sx) / 2 - box[0] * sx],
                       [0, sy, (sheet[1] - box[3] * sy) / 2 - box[1] * sy], [0, 0, 1]])
    drawings = []

    def visit(element, parent_matrix, inherited):
        tag = element.tag.split('}')[-1]
        if tag in ('title', 'desc', 'metadata'):
            return
        if tag not in ('svg', 'g', 'path') or (tag == 'svg' and element is not root):
            raise ValueError(f'Unsupported SVG element: {tag}. Convert artwork to paths first')
        styles = dict(inherited)
        allowed = {'fill', 'stroke', 'fill-rule', 'stroke-width', 'display', 'visibility', 'opacity', 'fill-opacity', 'stroke-opacity'}
        if any(key in element.attrib for key in ('mask', 'clip-path', 'filter', 'class', 'stroke-dasharray',
                                                'stroke-dashoffset', 'vector-effect', 'transform-origin')):
            raise ValueError('SVG clipping, effects, dashed strokes and stylesheet classes are unsupported')
        styles.update({key: value for key, value in element.attrib.items() if key in allowed})
        for declaration in element.get('style', '').split(';'):
            if not declaration.strip():
                continue
            key, separator, value = declaration.partition(':')
            if not separator or key.strip() not in allowed:
                raise ValueError(f'Unsupported SVG style: {key.strip()}')
            styles[key.strip()] = value.strip()
        if styles.get('display') == 'none' or styles.get('visibility') == 'hidden':
            return
        for key in ('opacity', 'fill-opacity', 'stroke-opacity'):
            if key in styles and styles[key] != '1':
                raise ValueError('SVG opacity must be 1; prepare solid laser artwork first')
        matrix = parent_matrix @ _transform(element.get('transform', ''))
        if tag == 'path':
            fill, stroke = styles.get('fill', 'black'), styles.get('stroke', 'none')
            if any('url(' in paint or paint in ('inherit', 'currentColor') for paint in (fill, stroke)):
                raise ValueError('SVG paint must be an explicit solid color or none')
            filled, stroked = fill != 'none', stroke != 'none'
            if filled == stroked:
                raise ValueError('Each SVG path must have either a fill (engrave) or a stroke (cut)')
            if filled and fill.lower().replace(' ', '') not in ('black', '#000', '#000000', 'rgb(0,0,0)'):
                raise ValueError('Engraving paths must use solid black fills; convert white cutouts to path holes')
            operation = 'FILL_VECTOR_ENGRAVING' if filled else 'VECTOR_CUTTING'
            transform = [matrix[0, 0], matrix[1, 0], matrix[0, 1], matrix[1, 1], matrix[0, 2], matrix[1, 2]]
            drawing = {'name': element.get('id') or f'{"Engrave" if filled else "Cut"} {len(drawings) + 1}',
                       'type': 'PATH', 'dPath': element.get('d'), 'transform': transform,
                       'fillRule': styles.get('fill-rule', 'nonzero')}
            try:
                bounds = vector_path(drawing).computeTightBounds()
            except (ValueError, TypeError, IndexError) as error:
                raise ValueError(f'Invalid SVG path: {error}') from None
            if not all(math.isfinite(v) for v in bounds) or bounds.isEmpty():
                raise ValueError('SVG contains an empty or non-finite path')
            if bounds.left() < -1e-4 or bounds.top() < -1e-4 or bounds.right() > sheet[0] + 1e-4 or bounds.bottom() > sheet[1] + 1e-4:
                raise ValueError('SVG artwork extends outside the sheet')
            drawing.update(x=bounds.left(), y=bounds.top(), width=bounds.width(), height=bounds.height())
            drawings.append((operation, drawing))
        for child in element:
            visit(child, matrix, styles)
    visit(root, matrix, {})
    if not drawings:
        raise ValueError('SVG contains no visible path artwork')
    return drawings, sheet


def import_svg(entries, source, *, name, sheet=None):
    """Create a new single-canvas project, preserving the source SVG's physical scale.

    The template's active canvas/device supplies unambiguous engraving and cut
    settings. Filled paths engrave, stroked paths cut. An optional sheet centers
    the SVG canvas and adds a locked, non-output sheet reference. No cloud calls.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Project name must not be empty')
    drawings, dimensions = _artwork(Path(source), sheet)
    validate_project(entries)
    cloned = clone_project(entries, name)
    project = json.loads(cloned['project.json'])
    old_cid, did = project['activeCanvasId'], project['activeDeviceId']
    canvas, old_drawings = load_canvas(cloned, old_cid)
    device = json.loads(cloned[f'devices/device-{did}.json'])
    processing = device['processing'][old_cid]
    if processing['activeMode'] != 'LASER_PLANE':
        raise ValueError('SVG import requires a template in flat-plane laser mode')
    old_mode = processing['modes']['LASER_PLANE']
    profiles = {**json.loads(cloned['profiles.json'])['profiles'], **old_mode.get('profiles', {})}
    enabled = {d['id'] for d in old_drawings if visible(d, canvas, set(old_mode.get('ignoredDisplayIds', [])))}
    cid = str(uuid4())
    new_profiles, patches, bindings = {}, {}, []
    operations = {operation for operation, _ in drawings}
    for operation in sorted(operations):
        candidates = {}
        for binding in old_mode['bindings']:
            if binding.get('shadowOf') or not enabled.intersection(binding['displayIds']):
                continue
            profile = profiles[binding['baseProfileId']]
            if profile['processingType'] != operation:
                continue
            values, material = deepcopy(profile.get('values', {})), {}
            for key in binding.get('patchIds', []):
                patch = old_mode['patches'][key]
                values.update(patch.get('overrides', {}))
                material.update(patch.get('material') or {})
            candidates[json.dumps([values, material], sort_keys=True)] = binding
        if not candidates:
            raise ValueError(f'Template has no enabled {operation} settings')
        if len(candidates) > 1:
            raise ValueError(f'Template has multiple different {operation} settings; choose an unambiguous template')
        binding = deepcopy(next(iter(candidates.values())))
        profile = deepcopy(profiles[binding['baseProfileId']])
        pid = 'profile:' + str(uuid4())
        profile['id'] = pid
        new_profiles[pid] = profile
        new_patch_ids = []
        for key in binding.get('patchIds', []):
            patch = deepcopy(old_mode['patches'][key])
            key = 'patch:' + str(uuid4())
            patch.update(id=key, profileId=pid)
            patches[key] = patch
            new_patch_ids.append(key)
        bindings.append({'bindingId': 'binding:' + str(uuid4()), 'canvasId': cid, 'mode': 'LASER_PLANE',
                         'baseProfileId': pid, 'patchIds': new_patch_ids, 'displayIds': []})
    layers = {'#000000': {'name': 'Engrave', 'order': 2, 'visible': True},
              '#ff0000': {'name': 'Cut', 'order': 1, 'visible': True}}
    displays = []
    for operation, drawing in drawings:
        fill = operation == 'FILL_VECTOR_ENGRAVING'
        color = '#000000' if fill else '#ff0000'
        identity = str(uuid4())
        drawing.update(id=identity, sourceId=identity, groupTags=[], groupTag='', visible=True,
                       visibleState=True, enableTransform=True, lockState=False, isFill=fill,
                       isClosePath=True, isCompoundPath=fill, layerTag=color, layerColor=color,
                       zOrder=len(displays), angle=0, alpha=1, customData={},
                       fill={'paintType': 'color', 'visible': fill, 'color': int(color[1:], 16), 'alpha': 1},
                       stroke={'paintType': 'color', 'visible': not fill, 'color': int(color[1:], 16), 'alpha': 1, 'width': 1})
        displays.append(drawing)
        next(b for b in bindings if new_profiles[b['baseProfileId']]['processingType'] == operation)['displayIds'].append(identity)
    ignored = []
    if sheet is not None:
        width, height = dimensions
        guide = deepcopy(displays[0])
        identity = str(uuid4())
        guide.update(id=identity, sourceId=identity, name=f'{width:g} x {height:g} mm sheet - NO OUTPUT',
                     dPath=f'M0 0H{width}V{height}H0Z', transform=[1, 0, 0, 1, 0, 0],
                     x=0, y=0, width=width, height=height, isFill=False, isCompoundPath=False,
                     layerTag='#808080', layerColor='#808080', lockState=True, zOrder=len(displays))
        guide['fill'].update(visible=False, color=0x808080)
        guide['stroke'].update(visible=True, color=0x808080)
        displays.append(guide)
        ignored.append(identity)
        bindings[0]['displayIds'].append(identity)
        layers['#808080'] = {'name': 'Sheet reference - NO OUTPUT', 'order': 0, 'visible': True}
    canvas.update(id=cid, title=name, hidden=False, groupData={}, layerData=layers,
                  chunkLayout={'displayCount': len(displays), 'chunkCount': 1, 'chunkIndexes': [0]})
    canvas.pop('batchData', None)
    canvas['extendInfo'] = {'type': '2d', 'displayProcessConfigMap': {}, 'rulerPluginData': {'rulerGuide': []}}
    mode = {'data': deepcopy(old_mode.get('data') or {}), 'ignoredDisplayIds': ignored,
            'profileRefs': list(new_profiles), 'patches': patches, 'bindings': bindings}
    mode['data'].update(pathPlanning='custom', isProcessByLayer=True)
    device.update(processing={cid: {'id': cid, 'activeMode': 'LASER_PLANE', 'modes': {'LASER_PLANE': mode}}}, customProjectData={})
    project.update(activeCanvasId=cid, modules={'canvases': [cid], 'devices': [did]})
    result = {'.format': b'v2', 'project.json': encode(project), 'profiles.json': encode({'profiles': new_profiles}),
              f'devices/device-{did}.json': encode(device), f'canvases/{cid}.json': encode(canvas),
              f'canvases/{cid}/displays-0.json': encode({'canvasId': cid, 'chunkIndex': 0, 'displays': displays})}
    if 'meta/persistence-meta.json' in entries:
        result['meta/persistence-meta.json'] = entries['meta/persistence-meta.json']
    result, _ = repair_project(result)
    refresh_cover(result)
    validate_project(result)
    return result
