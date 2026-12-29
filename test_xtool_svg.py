"""Synthetic SVG import and authenticated cloud workflow tests."""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from xtool_project import encode, read_project, write_project
from xtool_canvas import load_canvas
from xtool_cloud import Cloud
from xtool_conv import vector_path
from xtool_svg import import_svg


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


SVG = '''<svg xmlns="http://www.w3.org/2000/svg" width="30mm" height="20mm" viewBox="0 0 300 200">
<g transform="translate(20 30)" fill="black"><path id="art" fill-rule="evenodd" d="M0 0H80V80H0Z M20 20H60V60H20Z"/></g>
<g fill="none" stroke="red"><path id="outline" d="M0 0H300V200H0Z"/></g></svg>'''


class SvgTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        self.folder = Path(self.temp)
        self.source = self.folder / 'input.svg'
        self.source.write_text(SVG)

    def test_units_nested_transforms_holes_and_sheet_centering_preserve_settings(self):
        source = template()
        before = deepcopy(source)
        result = import_svg(source, self.source, name='Imported', sheet=(50, 40))
        self.assertEqual(source, before)
        project = json.loads(result['project.json'])
        self.assertNotEqual(project['projectId'], 'source')
        cid = project['activeCanvasId']
        canvas, displays = load_canvas(result, cid)
        self.assertEqual({d['name'] for d in displays}, {'art', 'outline'})
        self.assertEqual(set(canvas['layerData']), {'#000000', '#ff0000'})
        art = next(d for d in displays if d['name'] == 'art')
        path = vector_path(art)
        self.assertTrue(path.contains(13, 14))
        self.assertFalse(path.contains(16, 17))
        outline = vector_path(next(d for d in displays if d['name'] == 'outline'))
        self.assertEqual(tuple(outline.computeTightBounds()), (10, 10, 40, 30))
        device = json.loads(result['devices/device-MD2-1.json'])
        mode = device['processing'][cid]['modes']['LASER_PLANE']
        self.assertEqual(mode['data']['material'], 1)
        self.assertEqual(mode['data']['thickness'], 3)
        self.assertEqual(mode['ignoredDisplayIds'], [])
        self.assertEqual(mode['data']['pathPlanning'], 'custom')
        powers = {v['processingType']: v['values']['power'] for v in json.loads(result['profiles.json'])['profiles'].values()}
        self.assertEqual(powers, {'VECTOR_CUTTING': 100, 'FILL_VECTOR_ENGRAVING': 30})
        dest = self.folder / 'result.xs'
        write_project(result, dest)
        self.assertEqual(read_project(dest), result)

    def test_inches_and_default_meet_alignment(self):
        self.source.write_text('<svg width="2in" height="1in" viewBox="0 0 10 10"><path d="M0 0H10V10H0Z"/></svg>')
        result = import_svg(template(), self.source, name='Inches')
        cid = json.loads(result['project.json'])['activeCanvasId']
        _, displays = load_canvas(result, cid)
        bounds = vector_path(displays[0]).computeTightBounds()
        for actual, expected in zip(bounds, (12.7, 0, 38.1, 25.4)):
            self.assertAlmostEqual(actual, expected, places=4)

    def test_default_selects_s1_even_when_template_has_another_active_device(self):
        entries = template()
        project = json.loads(entries['project.json'])
        other = json.loads(entries['devices/device-MD2-1.json'])
        other.update(id='OTHER-1', deviceCode='OTHER', extId='Other machine')
        entries['devices/device-OTHER-1.json'] = encode(other)
        project['modules']['devices'].append('OTHER-1')
        project['activeDeviceId'] = 'OTHER-1'
        entries['project.json'] = encode(project)
        result = import_svg(entries, self.source, name='Default S1')
        saved = json.loads(result['project.json'])
        self.assertEqual(saved['activeDeviceId'], 'MD2-1')
        self.assertEqual(saved['extId'], 'S1')
        self.assertNotIn('devices/device-OTHER-1.json', result)
        result = import_svg(entries, self.source, name='Explicit other', device='OTHER')
        self.assertEqual(json.loads(result['project.json'])['activeDeviceId'], 'OTHER-1')

    def test_default_refuses_to_relabel_another_machines_settings_as_s1(self):
        entries = template()
        other = json.loads(entries['devices/device-MD2-1.json'])
        other['deviceCode'] = 'OTHER'
        entries['devices/device-MD2-1.json'] = encode(other)
        with self.assertRaisesRegex(ValueError, 'MD2.*S1'):
            import_svg(entries, self.source, name='No S1 settings')

    def test_unsupported_svg_and_too_small_sheet_fail_instead_of_dropping_art(self):
        for fragment in ['<image href="https://example.invalid/a.png"/>', '<text>Hi</text>',
                         '<use href="#a"/>', '<path d="M0 0H10V10Z" mask="url(#m)"/>',
                         '<path d="M0 0H10V10Z" style="opacity:.5"/>',
                         '<path d="M0 0H10V10Z" fill="white"/>',
                         '<path d="M0 0H10V10Z" fill="none" stroke="red" stroke-dasharray="2 2"/>',
                         '<g transform="banana(5)"><path d="M0 0H10V10Z"/></g>']:
            with self.subTest(fragment=fragment):
                self.source.write_text('<svg width="20mm" height="20mm">'+fragment+'</svg>')
                with self.assertRaises(ValueError): import_svg(template(), self.source, name='Invalid')
        self.source.write_text(SVG)
        for sheet in [(29, 20), (50, float('nan')), (0, 50)]:
            with self.subTest(sheet=sheet), self.assertRaises(ValueError):
                import_svg(template(), self.source, name='Invalid', sheet=sheet)

    def test_ambiguous_operation_settings_are_not_guessed(self):
        entries = template()
        device = json.loads(entries['devices/device-MD2-1.json'])
        mode = device['processing']['canvas']['modes']['LASER_PLANE']
        binding = deepcopy(mode['bindings'][0]); binding['bindingId'] = 'different'
        binding['patchIds'] = ['different']
        mode['patches']['different'] = {'id': 'different', 'profileId': binding['baseProfileId'], 'overrides': {'speed': 2}}
        mode['bindings'].append(binding)
        entries['devices/device-MD2-1.json'] = encode(device)
        with self.assertRaisesRegex(ValueError, 'multiple.*VECTOR_CUTTING'):
            import_svg(entries, self.source, name='Invalid')

    def test_cloud_import_uses_existing_auth_and_verified_upload(self):
        with patch('xtool_cloud.studio_session', return_value='dummy-token') as auth:
            cloud = Cloud()
        auth.assert_called_once_with()
        output = self.folder / 'created.xs'
        def download(identity, path):
            self.assertEqual(identity, 'template-id')
            write_project(template(), path)
        receipt = {'name': 'Imported', 'cloudProjectId': 'new-id', 'revision': 1, 'cloudSyncTime': 123}
        with patch.object(cloud, 'resolve', return_value={'cloudProjectId': 'template-id'}), \
             patch.object(cloud, 'download', side_effect=download), \
             patch.object(cloud, 'folder', return_value='folder-id'), \
             patch.object(cloud, 'upload', return_value=receipt) as upload, \
             patch('xtool_cloud.validate_publication', return_value={}):
            result = cloud.import_svg(self.source, template='Source', name='Imported', output=output, sheet=(50, 40), folder='Christmas')
        self.assertEqual(result['cloudProjectId'], 'new-id')
        upload.assert_called_once_with(output, name='Imported', folder_id='folder-id')
        self.assertTrue(output.exists())
        self.assertNotIn('dummy-token', output.read_bytes().decode('latin1'))

    def test_failed_upload_retains_prepared_file_and_is_not_retried(self):
        cloud = Cloud('dummy-token')
        output = self.folder / 'retained.xs'
        def download(identity, path): write_project(template(), path)
        with patch.object(cloud, 'resolve', return_value={'cloudProjectId': 'template-id'}), \
             patch.object(cloud, 'download', side_effect=download), \
             patch.object(cloud, 'upload', side_effect=ValueError('save failed')) as upload, \
             patch('xtool_cloud.validate_publication', return_value={}):
            with self.assertRaisesRegex(ValueError, 'retained.*retained.xs'):
                cloud.import_svg(self.source, template='Source', name='Imported', output=output)
        upload.assert_called_once()
        self.assertTrue(output.is_file())
        with patch.object(cloud, 'resolve') as resolve, self.assertRaisesRegex(ValueError, 'already exists'):
            cloud.import_svg(self.source, template='Source', name='Imported', output=output)
        resolve.assert_not_called()


if __name__ == '__main__': unittest.main()
