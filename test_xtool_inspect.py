"""Saved cloud placement inspection with synthetic archives only."""
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from xtool_canvas import load_canvas, write_canvas
from xtool_cloud import Cloud, main
from xtool_project import encode
from xtool_project_cli import inspect_project


PROJECT_ID = '0123456789abcdef01234567'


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


def project():
    entries = template()
    canvas, displays = load_canvas(entries, 'canvas')
    canvas['title'] = 'Front'
    displays[0].update(x=12.345678901234, y=-2.5, width=20, height=30,
                       transform=[0, 2, -3, 0, 100, 40])
    displays[1]['visible'] = False
    write_canvas(entries, canvas, displays)
    back = deepcopy(canvas)
    back.update(id='back', title='Back', hidden=True)
    write_canvas(entries, back, displays)
    metadata = json.loads(entries['project.json'])
    metadata['modules']['canvases'].append('back')
    entries['project.json'] = encode(metadata)
    device = json.loads(entries['devices/device-MD2-1.json'])
    mode = device['processing']['canvas']['modes']['LASER_PLANE']
    mode['data']['customSavedSetting'] = 42
    mode['patches']['override'] = {'profileId': 'VECTOR_CUTTING', 'overrides': {'power': 67, 'kerf': 0.123}, 'material': {'materialId': 'wood'}}
    mode['bindings'][0]['patchIds'] = ['override']
    device['processing']['back'] = deepcopy(device['processing']['canvas'])
    device['processing']['back']['id'] = 'back'
    for binding in device['processing']['back']['modes']['LASER_PLANE']['bindings']:
        binding['canvasId'] = 'back'
    entries['devices/device-MD2-1.json'] = encode(device)
    return entries


class InspectTests(unittest.TestCase):
    def setUp(self):
        self.entries = project()
        self.cloud = Cloud('dummy-token')
        self.detail = {'_id': PROJECT_ID, 'contentType': 'new_cloudv2', 'name': 'Saved project',
                       'revision': 7, 'cloudSyncTime': 123456, 'files': []}
        self.api = self.enterContext(patch.object(self.cloud, 'api', return_value=self.detail))
        self.enterContext(patch('xtool_cloud.read_manifest', return_value=self.entries))

    def test_cloud_download_reports_every_canvas_exact_saved_values_and_effective_settings(self):
        before = deepcopy(self.entries)
        temporary = set(Path.cwd().glob('.xtool-inspect-*'))
        result = self.cloud.inspect(PROJECT_ID)
        self.assertEqual(result['revision'], 7)
        self.assertEqual(result['cloudSyncTime'], 123456)
        self.assertEqual(result['cloudProjectId'], PROJECT_ID)
        self.assertEqual(result['active_canvas_id'], 'canvas')
        self.assertEqual([c['id'] for c in result['canvases']], ['canvas', 'back'])
        front, back = result['canvases']
        obj = front['objects'][0]
        self.assertEqual(obj['x'], 12.345678901234)
        self.assertEqual((obj['y'], obj['width'], obj['height']), (-2.5, 20, 30))
        self.assertEqual(obj['transform'], [0, 2, -3, 0, 100, 40])
        self.assertEqual(obj['transformed_bounds'], {'x': 70, 'y': 40, 'width': 30, 'height': 20})
        self.assertEqual(obj['processing'][0]['values']['power'], 67)
        self.assertEqual(obj['processing'][0]['values']['kerf'], 0.123)
        self.assertEqual(obj['processing'][0]['material'], {'materialId': 'wood'})
        self.assertEqual(front['processing']['data']['customSavedSetting'], 42)
        self.assertFalse(front['objects'][1]['enabled'])
        self.assertTrue(all(not obj['enabled'] for obj in back['objects']))
        self.assertIn('not live machine-job placement', result['placement'])
        self.assertEqual(self.entries, before)
        self.assertEqual(set(Path.cwd().glob('.xtool-inspect-*')), temporary)
        self.assertTrue(all(call.args == (f'/front/project/{PROJECT_ID}/detail/v2',) and not call.kwargs
                            for call in self.api.call_args_list))

    def test_canvas_selection_by_title_or_id_does_not_change_saved_active_canvas(self):
        for selector in ('Back', 'back'):
            with self.subTest(selector=selector):
                result = self.cloud.inspect(PROJECT_ID, canvas=selector)
                self.assertEqual(result['selected_canvas_id'], 'back')
                self.assertEqual(result['active_canvas_id'], 'canvas')
                self.assertEqual([c['id'] for c in result['canvases']], ['back'])
        with self.assertRaisesRegex(ValueError, 'No canvas matches'):
            self.cloud.inspect(PROJECT_ID, canvas='missing')
        canvas, displays = load_canvas(self.entries, 'back')
        canvas['title'] = 'Front'
        write_canvas(self.entries, canvas, displays)
        with self.assertRaisesRegex(ValueError, 'Ambiguous canvas'):
            self.cloud.inspect(PROJECT_ID, canvas='Front')

    def test_download_failure_cleans_up_and_returns_no_partial_report(self):
        before = set(Path.cwd().glob('.xtool-inspect-*'))
        with patch('xtool_cloud.read_manifest', side_effect=ValueError('missing cloud object')):
            with self.assertRaisesRegex(ValueError, 'missing cloud object'):
                self.cloud.inspect(PROJECT_ID)
        self.assertEqual(set(Path.cwd().glob('.xtool-inspect-*')), before)

    def test_cli_emits_json_and_passes_canvas_selection(self):
        output = StringIO()
        with patch('xtool_cloud.Cloud', return_value=self.cloud), patch('sys.stdout', output), \
                patch('sys.argv', ['xtool-cloud', 'inspect', PROJECT_ID, '--canvas', 'Back']):
            main()
        result = json.loads(output.getvalue())
        self.assertEqual(result['selected_canvas_id'], 'back')
        self.assertEqual(result['revision'], 7)

    def test_external_vectors_text_glyph_transforms_and_unavailable_geometry(self):
        canvas, displays = load_canvas(self.entries, 'canvas')
        displays[0].pop('dPath')
        displays[0]['vectorRef'] = {'bucketType': 'svg', 'originalField': 'dPath', 'vectorHash': 'shape'}
        self.entries['vectors/svg/data-0.json'] = encode({'entries': {'shape': 'M0 0H10V10H0Z'}})
        displays[1].update(type='TEXT', text='A', transform=[1, 0, 0, 1, 900, 900], charJSONs=[{
            'type': 'PATH', 'dPath': 'M0 0H5V7H0Z', 'transform': [-1, 0, 0, 1, 20, 30]}])
        write_canvas(self.entries, canvas, displays)
        objects = inspect_project(self.entries)['canvases'][0]['objects']
        self.assertEqual(objects[0]['transformed_bounds'], {'x': 70, 'y': 40, 'width': 30, 'height': 20})
        self.assertEqual(objects[1]['transformed_bounds'], {'x': 15, 'y': 30, 'width': 5, 'height': 7})
        displays[1]['charJSONs'] = []
        write_canvas(self.entries, canvas, displays)
        obj = inspect_project(self.entries)['canvases'][0]['objects'][1]
        self.assertIsNone(obj['transformed_bounds'])
        self.assertEqual(obj['bounds_error'], 'Text has no saved glyph outlines')


if __name__ == '__main__':
    unittest.main()
