"""Append regressions use synthetic archives and the headless native serializer."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from xtool_canvas import append_canvases, combine_canvases, load_canvas
from xtool_native import STUDIO_ASAR, check_native_project
from xtool_project import encode, read_project, validate_project, write_project
from xtool_project_cli import main


def template():
    profiles = {op: {'id': op, 'processingType': op, 'values': {
        'power': power, 'speed': speed, 'repeat': 1, 'density': 100,
        'processingLightSource': 'blue'}} for op, power, speed in (
        ('VECTOR_CUTTING', 100, 13), ('FILL_VECTOR_ENGRAVING', 30, 200))}
    displays = [{'id': op, 'type': 'PATH', 'dPath': 'M0 0H10V10H0Z',
                 'transform': [1, 0, 0, 1, 0, 0]} for op in profiles]
    mode = {'data': {'material': 1, 'thickness': 3}, 'patches': {},
            'profileRefs': list(profiles), 'ignoredDisplayIds': [],
            'bindings': [{'bindingId': op, 'canvasId': 'canvas', 'mode': 'LASER_PLANE',
                          'baseProfileId': op, 'patchIds': [], 'displayIds': [op]} for op in profiles]}
    return {'.format': b'v2', 'meta/persistence-meta.json': b'{}',
        'project.json': encode({'schemaMeta': {'format': 'directory'}, 'projectId': 'source',
            'projectName': 'Source', 'activeCanvasId': 'canvas', 'activeDeviceId': 'MD2-1',
            'modules': {'canvases': ['canvas'], 'devices': ['MD2-1']}}),
        'canvases/canvas.json': encode({'id': 'canvas', 'title': 'Source', 'layerData': {}, 'groupData': {},
            'chunkLayout': {'displayCount': 2, 'chunkCount': 1, 'chunkIndexes': [0]}}),
        'canvases/canvas/displays-0.json': encode({'canvasId': 'canvas', 'chunkIndex': 0, 'displays': displays}),
        'devices/device-MD2-1.json': encode({'id': 'MD2-1', 'deviceCode': 'MD2', 'extId': 'S1', 'power': [40],
            'processing': {'canvas': {'id': 'canvas', 'activeMode': 'LASER_PLANE', 'modes': {'LASER_PLANE': mode}}}}),
        'profiles.json': encode({'profiles': profiles})}


class AppendTests(unittest.TestCase):
    def test_preserves_four_existing_canvases_and_all_base_metadata(self):
        source = template()
        base = combine_canvases({str(i): [(source, 'canvas', i * 30, 15)] for i in range(4)}, 'Existing')
        project = json.loads(base['project.json'])
        original_ids = project['modules']['canvases'][:]
        project.update(activeCanvasId=original_ids[2], cover='resources/project-cover.png',
                       customProjectData={'user': 'keep'}, versionInfo={'savedAt': 123})
        base['project.json'] = encode(project)
        base['resources/project-cover.png'] = b'original cover'
        base['resources/unreferenced.bin'] = b'keep this too'
        base['meta/custom.json'] = b'{ "spacing": "also preserved" }'
        profiles = json.loads(base['profiles.json'])
        profiles['custom'] = {'keep': True}
        base['profiles.json'] = encode(profiles)
        before, source_before = dict(base), dict(source)
        result = append_canvases(base, {'New 1': [(source, 'canvas', 40, 20)],
                                        'New 2': [(source, 'canvas', 0, 0)]})
        self.assertEqual(base, before)
        self.assertEqual(source, source_before)
        changed = {'project.json', 'profiles.json', 'devices/device-MD2-1.json'}
        for path, data in base.items():
            if path not in changed:
                self.assertEqual(result[path], data, path)
        saved = json.loads(result['project.json'])
        self.assertEqual(saved['modules']['canvases'][:4], original_ids)
        added_ids = saved['modules']['canvases'][4:]
        self.assertEqual(len(added_ids), 2)
        saved['modules']['canvases'] = original_ids
        self.assertEqual(saved, project)
        saved_profiles = json.loads(result['profiles.json'])
        self.assertEqual(saved_profiles['custom'], profiles['custom'])
        for identity, profile in profiles['profiles'].items():
            self.assertEqual(saved_profiles['profiles'][identity], profile)
        device = json.loads(base['devices/device-MD2-1.json'])
        saved_device = json.loads(result['devices/device-MD2-1.json'])
        for identity in added_ids:
            del saved_device['processing'][identity]
        self.assertEqual(saved_device, device)
        all_ids = []
        for identity in original_ids + added_ids:
            _, displays = load_canvas(result, identity)
            all_ids.extend([identity, *[d['id'] for d in displays]])
        self.assertEqual(len(all_ids), len(set(all_ids)))
        _, added = load_canvas(result, added_ids[0])
        self.assertEqual(added[0]['transform'], [1, 0, 0, 1, 40, 20])
        validate_project(result)

    def test_copies_referenced_resources_vectors_and_independent_processing(self):
        base, source = template(), template()
        base['resources/shared.bin'] = b'base resource'
        source['resources/shared.bin'] = b'source resource'
        chunk = json.loads(source['canvases/canvas/displays-0.json'])
        shape = chunk['displays'][0]
        geometry = shape.pop('dPath')
        shape.update(vectorRef={'bucketType': 'svg', 'originalField': 'dPath', 'vectorHash': 'shape'},
                     customData={'resource': 'resources/shared.bin'})
        source['canvases/canvas/displays-0.json'] = encode(chunk)
        source['vectors/svg/data-0.json'] = encode({'entries': {'shape': geometry}})
        device = json.loads(source['devices/device-MD2-1.json'])
        mode = device['processing']['canvas']['modes']['LASER_PLANE']
        mode['data'] = {'material': 6, 'thickness': 7.5, 'pathPlanning': 'custom'}
        mode['patches']['patch'] = {'id': 'patch', 'profileId': 'VECTOR_CUTTING',
                                  'overrides': {'power': 73, 'speed': 19}, 'material': {'materialId': 987}}
        mode['bindings'][0]['patchIds'] = ['patch']
        source['devices/device-MD2-1.json'] = encode(device)
        before = dict(source)
        result = append_canvases(base, {'A': [(source, 'canvas', 0, 0)], 'B': [(source, 'canvas', 0, 0)]})
        self.assertEqual(source, before)
        self.assertEqual(result['resources/shared.bin'], b'base resource')
        added_ids = json.loads(result['project.json'])['modules']['canvases'][1:]
        processing = json.loads(result['devices/device-MD2-1.json'])['processing']
        bindings, patches, profiles = [], [], []
        for identity in added_ids:
            _, displays = load_canvas(result, identity)
            self.assertEqual(displays[0]['dPath'], geometry)
            self.assertNotIn('vectorRef', displays[0])
            resource = displays[0]['customData']['resource']
            self.assertNotEqual(resource, 'resources/shared.bin')
            self.assertEqual(result[resource], b'source resource')
            imported = processing[identity]['modes']['LASER_PLANE']
            self.assertEqual(imported['data'], mode['data'])
            imported_patch = next(iter(imported['patches'].values()))
            self.assertEqual(imported_patch['overrides'], mode['patches']['patch']['overrides'])
            self.assertEqual(imported_patch['material'], mode['patches']['patch']['material'])
            bindings.extend(b['bindingId'] for b in imported['bindings'])
            patches.extend(imported['patches'])
            profiles.extend(imported['profileRefs'])
        for identities in (bindings, patches, profiles):
            self.assertEqual(len(identities), len(set(identities)))

    def test_incompatible_devices_and_empty_additions_leave_base_untouched(self):
        base = template()
        before = dict(base)
        for change in ('device', 'configuration', 'empty'):
            with self.subTest(change=change):
                source = template()
                if change == 'device':
                    project = json.loads(source['project.json'])
                    project['modules']['devices'] = ['other']
                    project['activeDeviceId'] = 'other'
                    source['project.json'] = encode(project)
                    device = json.loads(source.pop('devices/device-MD2-1.json'))
                    device['id'] = 'other'
                    source['devices/device-other.json'] = encode(device)
                if change == 'configuration':
                    device = json.loads(source['devices/device-MD2-1.json'])
                    device['power'] = [20]
                    source['devices/device-MD2-1.json'] = encode(device)
                with self.assertRaises(ValueError):
                    append_canvases(base, {} if change == 'empty' else {'New': [(source, 'canvas', 0, 0)]})
                self.assertEqual(base, before)

    def test_cli_keeps_revision_and_never_applies_defaults(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            base, source, output = [Path(folder) / name for name in ('base.xs', 'source.xs', 'output.xs')]
            write_project(template(), base)
            write_project(template(), source)
            snapshot = {'cloudProjectId': 'existing', 'revision': 42, 'cloudSyncTime': 123}
            base.with_suffix('.xs.cloud.json').write_text(json.dumps(snapshot))
            with patch('xtool_project_cli.xtool_presets.load_defaults', side_effect=AssertionError('no defaults')), \
                    patch('xtool_project_cli.validate_processing_project', return_value={}), \
                    patch('xtool_project_cli.check_native_project', return_value={}), redirect_stdout(StringIO()):
                main(['append', str(base), '--from', str(source), '--canvas', 'canvas', '-o', str(output)])
            self.assertEqual(json.loads(output.with_suffix('.xs.cloud.json').read_text()), snapshot)
            saved = read_project(output)
            self.assertEqual(saved['canvases/canvas/displays-0.json'], template()['canvases/canvas/displays-0.json'])
            self.assertEqual(len(json.loads(saved['project.json'])['modules']['canvases']), 2)

    @unittest.skipUnless(STUDIO_ASAR.is_file() and shutil.which('node'), 'Installed Studio and Node required')
    def test_native_load_save_and_parameter_edit_isolation(self):
        source = template()
        base = combine_canvases({str(i): [(source, 'canvas', 30 * i, 0)] for i in range(4)}, 'Existing')
        result = append_canvases(base, {'Extra 1': [(source, 'canvas', 0, 0)],
                                       'Extra 2': [(source, 'canvas', 0, 0)]})
        report = check_native_project(result)
        self.assertTrue(report['geometry_preserved'])
        self.assertTrue(report['processing_preserved'])
        self.assertEqual(len(report['canvases']), 6)
        self.assertEqual(len(report['edit_probes']), 6)
        self.assertEqual([c['id'] for c in report['canvases']][:4], json.loads(base['project.json'])['modules']['canvases'])


if __name__ == '__main__':
    unittest.main()
