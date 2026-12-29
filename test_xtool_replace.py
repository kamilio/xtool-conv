"""Canvas replacement preserves the untouched package, using synthetic artwork."""

import json
import shutil
import unittest

from test_xtool_append import template
from xtool_canvas import combine_canvases, load_canvas, replace_canvases
from xtool_native import STUDIO_ASAR, check_native_project
from xtool_project import encode, validate_project
from xtool_project_cli import inspect_project


class ReplaceTests(unittest.TestCase):
    def setUp(self):
        self.source = template()
        self.base = combine_canvases({f'{i:02} Sheet': [(self.source, 'canvas', i * 30, 15)]
                                     for i in range(1, 7)}, 'Existing')
        self.project = json.loads(self.base['project.json'])
        self.ids = self.project['modules']['canvases']
        self.project.update(customProjectData={'keep': True}, cover='resources/original.png')
        self.base['project.json'] = encode(self.project)
        self.base['resources/original.png'] = b'original cover'
        self.base['meta/custom.json'] = b'{ "keep": "exact bytes" }'
        # Source has different saved power, speed, passes, material and placement.
        profiles = json.loads(self.source['profiles.json'])
        profiles['profiles']['VECTOR_CUTTING']['values'].update(power=75, speed=15, repeat=1)
        self.source['profiles.json'] = encode(profiles)
        device = json.loads(self.source['devices/device-MD2-1.json'])
        device['processing']['canvas']['modes']['LASER_PLANE']['data'] = {'material': 8, 'thickness': 4}
        self.source['devices/device-MD2-1.json'] = encode(device)
        chunk = json.loads(self.source['canvases/canvas/displays-0.json'])
        chunk['displays'][0]['transform'] = [1, 0, 0, 1, 42, 23]
        self.source['canvases/canvas/displays-0.json'] = encode(chunk)

    def test_replace_front_reverse_remove_extras_preserve_building_and_project_identity(self):
        before, source_before = dict(self.base), dict(self.source)
        result = replace_canvases(self.base, {self.ids[0]: (self.source, 'canvas'),
                                             self.ids[1]: (self.source, 'canvas')}, remove=self.ids[3:])
        self.assertEqual(self.base, before)
        self.assertEqual(self.source, source_before)
        expected_project = {**self.project, 'modules': {**self.project['modules'], 'canvases': self.ids[:3]}}
        self.assertEqual(json.loads(result['project.json']), expected_project)
        # The entire untouched building canvas keeps its bytes, IDs and placement.
        building = self.ids[2]
        for path, content in before.items():
            if path == f'canvases/{building}.json' or path.startswith(f'canvases/{building}/') or path.startswith(('meta/', 'resources/')):
                self.assertEqual(result[path], content, path)
        before_device = json.loads(before['devices/device-MD2-1.json'])
        after_device = json.loads(result['devices/device-MD2-1.json'])
        self.assertEqual(after_device['processing'][building], before_device['processing'][building])
        self.assertEqual(set(after_device['processing']), set(self.ids[:3]))
        self.assertEqual({k: v for k, v in after_device.items() if k != 'processing'},
                         {k: v for k, v in before_device.items() if k != 'processing'})
        for cid in self.ids[3:]:
            self.assertFalse(any(p == f'canvases/{cid}.json' or p.startswith(f'canvases/{cid}/') for p in result))
        existing_profiles = json.loads(before['profiles.json'])['profiles']
        saved_profiles = json.loads(result['profiles.json'])['profiles']
        for pid, profile in existing_profiles.items():
            self.assertEqual(saved_profiles[pid], profile)
        all_ids = []
        report = inspect_project(result)
        for index in (0, 1):
            canvas, displays = load_canvas(result, self.ids[index])
            self.assertEqual(canvas['title'], f'{index + 1:02} Sheet')
            self.assertEqual(displays[0]['transform'], [1, 0, 0, 1, 42, 23])
            self.assertEqual(report['canvases'][index]['processing']['data'], {'material': 8, 'thickness': 4})
            values = report['canvases'][index]['objects'][0]['processing'][0]['values']
            self.assertEqual((values['power'], values['speed'], values['repeat']), (75, 15, 1))
            all_ids.extend(d['id'] for d in displays)
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertFalse(set(all_ids) & {d['id'] for d in load_canvas(before, building)[1]})
        validate_project(result)

    def test_replacement_keeps_destination_visibility_and_original_order(self):
        cid = self.ids[1]
        canvas = json.loads(self.base[f'canvases/{cid}.json'])
        canvas['hidden'] = True
        self.base[f'canvases/{cid}.json'] = encode(canvas)
        result = replace_canvases(self.base, {cid: (self.source, 'canvas')})
        self.assertTrue(load_canvas(result, cid)[0]['hidden'])
        self.assertEqual(json.loads(result['project.json']), self.project)
        self.assertEqual(load_canvas(result, self.ids[0]), load_canvas(self.base, self.ids[0]))

    def test_invalid_targets_removals_and_sources_do_not_mutate_inputs(self):
        before, source_before = dict(self.base), dict(self.source)
        for replacements, remove, message in (
                ({'missing': (self.source, 'canvas')}, [], 'not registered'),
                ({self.ids[0]: (self.source, 'canvas')}, ['missing'], 'not registered'),
                ({self.ids[0]: (self.source, 'canvas')}, [self.ids[0]], 'replace and remove'),
                ({}, [self.ids[0]], 'active canvas'),
                ({self.ids[1]: (self.source, 'missing')}, [], 'not registered')):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                replace_canvases(self.base, replacements, remove=remove)
            self.assertEqual(self.base, before)
            self.assertEqual(self.source, source_before)

    def test_remove_only_preserves_remaining_canvas_bytes_and_settings(self):
        result = replace_canvases(self.base, {}, remove=self.ids[3:])
        for cid in self.ids[:3]:
            for path, content in self.base.items():
                if path == f'canvases/{cid}.json' or path.startswith(f'canvases/{cid}/'):
                    self.assertEqual(result[path], content)
        self.assertEqual(json.loads(result['project.json'])['modules']['canvases'], self.ids[:3])
        validate_project(result)

    @unittest.skipUnless(STUDIO_ASAR.is_file() and shutil.which('node'), 'Installed Studio and Node required')
    def test_native_load_save_and_parameter_isolation_after_replacement(self):
        # No cover in the synthetic native test, since the preservation fixture uses arbitrary bytes.
        self.project.pop('cover')
        self.base['project.json'] = encode(self.project)
        del self.base['resources/original.png']
        result = replace_canvases(self.base, {self.ids[0]: (self.source, 'canvas'),
                                             self.ids[1]: (self.source, 'canvas')}, remove=self.ids[3:])
        report = check_native_project(result)
        self.assertTrue(report['geometry_preserved'])
        self.assertTrue(report['processing_preserved'])
        self.assertEqual([c['id'] for c in report['canvases']], self.ids[:3])
        self.assertEqual(len(report['edit_probes']), 3)


if __name__ == '__main__':
    unittest.main()
