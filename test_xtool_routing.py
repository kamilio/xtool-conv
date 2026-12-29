"""Existing-project routing regressions with synthetic files and no cloud access."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_xtool_inspect import project
from xtool_canvas import load_canvas, write_canvas
from xtool_cloud import Cloud, main
from xtool_project import edit_names, read_project, write_project


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        self.source = self.folder / 'downloaded.xs'
        self.output = self.folder / 'edited.xs'
        self.sidecar = self.source.with_suffix('.xs.cloud.json')
        self.snapshot = {'cloudProjectId': 'existing', 'revision': 4, 'cloudSyncTime': 123}
        self.entries = project()
        for canvas_id in ('canvas', 'back'):
            canvas, displays = load_canvas(self.entries, canvas_id)
            displays[0].update(type='TEXT', text='Same text', name='Name — double-click to edit')
            write_canvas(self.entries, canvas, displays)
        write_project(self.entries, self.source)
        self.sidecar.write_text(json.dumps(self.snapshot))
        # These tests exercise routing, not font shaping or native serialization.
        self.enterContext(patch('xtool_project.set_text', side_effect=lambda obj, text, *args: obj.update(text=text)))
        self.enterContext(patch('xtool_project.refresh_cover'))
        self.enterContext(patch('xtool_cloud.validate_publication', return_value={}))
        self.network = self.enterContext(patch('xtool_cloud.request', side_effect=AssertionError('No network')))

    def cli(self, args):
        output = StringIO()
        with patch('sys.argv', ['xtool-cloud', *args]), redirect_stdout(output):
            main()
        return json.loads(output.getvalue())

    def test_upload_without_replace_rejects_provenance_before_auth_or_clone(self):
        for contents in (json.dumps(self.snapshot), '{}', 'invalid json', None):
            with self.subTest(contents=contents):
                self.sidecar.unlink()
                if contents is None:
                    self.sidecar.symlink_to(self.folder / 'missing')
                else:
                    self.sidecar.write_text(contents)
                with patch('xtool_cloud.Cloud') as cloud, patch('xtool_project.clone_project') as clone, \
                        redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
                    self.cli(['upload', str(self.source), '--name', 'Fixed variant', '--folder', 'Example'])
                self.assertIn('Use --replace', error.getvalue())
                cloud.assert_not_called()
                clone.assert_not_called()
                self.assertEqual(read_project(self.source), self.entries)

    def test_new_local_upload_still_clones_and_uploads_without_provenance(self):
        self.sidecar.unlink()
        cloud = Mock()
        receipt = {'cloudProjectId': 'new', 'revision': 1}
        def upload(source, **kwargs):
            self.assertFalse(source.with_suffix('.xs.cloud.json').exists())
            saved = json.loads(read_project(source)['project.json'])
            self.assertNotEqual(saved['projectId'], json.loads(self.entries['project.json'])['projectId'])
            self.assertEqual(saved['projectName'], 'New design')
            return receipt
        cloud.upload.side_effect = upload
        before = set(Path.cwd().glob('xtool-create-*'))
        with patch('xtool_cloud.Cloud', return_value=cloud):
            self.assertEqual(self.cli(['upload', str(self.source), '--name', 'New design']), receipt)
        cloud.upload.assert_called_once()
        self.assertEqual(set(Path.cwd().glob('xtool-create-*')), before)
        self.assertEqual(read_project(self.source), self.entries)

    def test_api_rejects_creation_and_mismatched_replacement_provenance_before_network(self):
        cloud = Cloud('dummy-token')
        for args, message in (({}, 'Use --replace'),
                ({'project_id': 'other', 'expected_sync': 123, 'expected_revision': 4}, 'different cloud project'),
                ({'project_id': 'existing', 'expected_sync': 124, 'expected_revision': 4}, 'differs'),
                ({'project_id': 'existing', 'expected_sync': 123, 'expected_revision': 5}, 'differs')):
            with self.subTest(args=args), patch.object(cloud, 'detail') as detail:
                with self.assertRaisesRegex(ValueError, message):
                    cloud.upload(self.source, **args)
                detail.assert_not_called()
        self.network.assert_not_called()

    def test_matching_api_provenance_allows_verified_unchanged_replacement(self):
        cloud = Cloud('dummy-token')
        detail = {'id': 'source', 'name': 'Existing', 'revision': 4, 'cloudSyncTime': 123,
                  'files': [{'path': name, 'hash': 'sha256:' + hashlib.sha256(data).hexdigest(), 'size': len(data)}
                            for name, data in self.entries.items() if name != '.format']}
        with patch.object(cloud, 'detail', return_value=detail), \
                patch('xtool_cloud.read_manifest', return_value=self.entries) as readback:
            result = cloud.upload(self.source, project_id='existing', expected_sync=123, expected_revision=4)
        self.assertTrue(result['unchanged'])
        self.assertEqual(result['cloudProjectId'], 'existing')
        readback.assert_called_once()
        self.network.assert_not_called()

    def test_cli_replace_keeps_identity_revision_and_refreshes_sidecar(self):
        cloud = Mock()
        cloud.resolve.return_value = {'cloudProjectId': 'existing'}
        cloud.upload.return_value = {**self.snapshot, 'revision': 5, 'cloudSyncTime': 124}
        with patch('xtool_cloud.Cloud', return_value=cloud), patch('xtool_project.clone_project') as clone:
            self.cli(['upload', str(self.source), '--replace', 'existing'])
        clone.assert_not_called()
        cloud.upload.assert_called_once_with(self.source, name=None, project_id='existing',
                                             expected_sync=123, expected_revision=4)
        self.assertEqual(json.loads(self.sidecar.read_text()), cloud.upload.return_value)
        self.assertEqual(read_project(self.source), self.entries)

    def test_canvas_scoped_api_edit_preserves_other_canvas_ids_active_canvas_and_processing(self):
        before = dict(self.entries)
        for match in ('Same text', 'VECTOR_CUTTING', None):
            with self.subTest(match=match):
                edited, count = edit_names(self.entries, 'Changed', match=match, canvas_id='back')
                self.assertEqual(count, 1)
                self.assertEqual(load_canvas(edited, 'back')[1][0]['text'], 'Changed')
                for name, data in before.items():
                    if name != 'canvases/back/displays-0.json':
                        self.assertEqual(edited[name], data, name)
                self.assertEqual(self.entries, before)
        with self.assertRaisesRegex(ValueError, 'not registered'):
            edit_names(self.entries, 'Changed', canvas_id='missing')
        with self.assertRaisesRegex(ValueError, 'Ambiguous text object ID'):
            edit_names(self.entries, 'Changed', match='VECTOR_CUTTING')

    def test_unscoped_bulk_text_edit_remains_explicitly_supported(self):
        edited, count = edit_names(self.entries, 'Changed', match='Same text')
        self.assertEqual(count, 2)
        self.assertTrue(all(load_canvas(edited, cid)[1][0]['text'] == 'Changed' for cid in ('canvas', 'back')))

    def test_edit_file_resolves_title_or_id_and_carries_provenance_without_cloud_access(self):
        for selector in ('Back', 'back'):
            with self.subTest(selector=selector), patch('xtool_cloud.Cloud') as cloud:
                self.cli(['edit-file', str(self.source), '--canvas', selector,
                          '--match', 'Same text', '--text', 'Changed', '-o', str(self.output)])
                cloud.assert_not_called()
                edited = read_project(self.output)
                self.assertEqual(edited['canvases/canvas/displays-0.json'], self.entries['canvases/canvas/displays-0.json'])
                self.assertEqual(load_canvas(edited, 'back')[1][0]['text'], 'Changed')
                output_sidecar = self.output.with_suffix('.xs.cloud.json')
                self.assertEqual(json.loads(output_sidecar.read_text()), self.snapshot)
                self.output.unlink()
                output_sidecar.unlink()

    def test_unknown_or_ambiguous_canvas_refuses_output(self):
        canvas, displays = load_canvas(self.entries, 'back')
        canvas['title'] = 'Front'
        write_canvas(self.entries, canvas, displays)
        self.source.unlink()
        write_project(self.entries, self.source)
        for selector, message in (('Front', 'Ambiguous canvas'), ('missing', 'No canvas matches')):
            with self.subTest(selector=selector), redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit):
                self.cli(['edit-file', str(self.source), '--canvas', selector,
                          '--text', 'Changed', '-o', str(self.output)])
            self.assertIn(message, error.getvalue())
            self.assertFalse(self.output.exists())
            self.assertFalse(self.output.with_suffix('.xs.cloud.json').exists())

    def test_remote_edit_uses_selected_canvas_and_replaces_downloaded_project(self):
        cloud = Mock()
        cloud.resolve.return_value = {'cloudProjectId': 'existing'}
        def download(identity, source):
            write_project(self.entries, source)
            source.with_suffix('.xs.cloud.json').write_text(json.dumps(self.snapshot))
            return self.snapshot
        cloud.download.side_effect = download
        cloud.upload.return_value = {**self.snapshot, 'revision': 5, 'cloudSyncTime': 124}
        with patch('xtool_cloud.Cloud', return_value=cloud):
            self.cli(['edit', 'existing', '--canvas', 'back', '--match', 'Same text',
                      '--text', 'Changed', '-o', str(self.output)])
        cloud.upload.assert_called_once_with(self.output, name=None, folder_id=None, project_id='existing',
                                             expected_sync=123, expected_revision=4)
        edited = read_project(self.output)
        self.assertEqual(edited['canvases/canvas/displays-0.json'], self.entries['canvases/canvas/displays-0.json'])
        self.assertEqual(load_canvas(edited, 'back')[1][0]['text'], 'Changed')
        self.assertEqual(json.loads(self.output.with_suffix('.xs.cloud.json').read_text()), cloud.upload.return_value)


if __name__ == '__main__':
    unittest.main()
