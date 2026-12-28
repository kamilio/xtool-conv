from pathlib import Path
import platform
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from xtool_native.planning import PLANNER, check_native_layer_order


@unittest.skipUnless(sys.platform == 'darwin' and platform.machine() == 'arm64'
                     and PLANNER.is_file() and shutil.which('node'),
                     'requires installed Studio, Node.js, and Apple Silicon macOS')
class NativePlanningTests(unittest.TestCase):
    def test_native_layer_order_and_unique_cut_edges_under_confinement(self):
        before = set(Path.cwd().glob('.native-planning-*'))
        result = check_native_layer_order()
        self.assertEqual(result['source_layer_ids'], {'auto': [1, 1, 1, 1], 'custom': [3, 1, 4, 2]})
        self.assertEqual(result['executed_layer_ids'], [1, 2, 3, 4])
        self.assertEqual(result['cut_segments'], 16)
        self.assertEqual(result['cut_length_mm'], 96)
        self.assertEqual(result['native_code'], 0)
        self.assertEqual(result['confinement'], {key: True for key in (
            'outside_read', 'outside_write', 'network_connect', 'network_bind',
            'unix_connect', 'unix_bind', 'fork', 'spawn', 'exec')})
        self.assertEqual(set(Path.cwd().glob('.native-planning-*')), before)

    def test_changed_library_fails_before_any_subprocess(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            library = Path(directory) / 'unverified.dylib'
            library.write_bytes(b'not a verified vendor library')
            with patch('xtool_native.planning.PLANNER', library), patch('subprocess.run') as run:
                with self.assertRaisesRegex(ValueError, 'Unsupported native planning library'):
                    check_native_layer_order()
                run.assert_not_called()

    def test_changed_native_source_hashes_fail_before_any_subprocess(self):
        for name in ('BASE_HASH', 'ROUTER_HASH'):
            with self.subTest(source=name), patch('xtool_native.planning.' + name, 'unverified'):
                with patch('subprocess.run') as run:
                    with self.assertRaisesRegex(ValueError, 'Unsupported Studio planning source hashes'):
                        check_native_layer_order()
                    run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
