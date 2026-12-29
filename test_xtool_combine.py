"""Combine local files without replacing saved processing with cloud presets."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xtool_canvas import load_canvas
from xtool_project import encode, read_project, write_project
from xtool_project_cli import combine_layout


class CombineTests(unittest.TestCase):
    def test_layout_preserves_distinct_profiles_patches_material_and_placement(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            directory = Path(directory)
            expected = {}
            originals = {}
            placements = []
            for number in (1, 2):
                profiles, displays = {}, []
                mode = {"data": {"material": 123, "thickness": 4.1, "pathPlanning": "auto"},
                        "bindings": [], "patches": {}, "profileRefs": []}
                for operation in ("VECTOR_CUTTING", "FILL_VECTOR_ENGRAVING"):
                    profile_id, patch_id, display_id = f"profile-{operation}", f"patch-{operation}", f"display-{operation}"
                    profile = {"id": profile_id, "processingType": operation,
                               "values": {"power": 20 + number, "speed": 40 + number, "repeat": number + 1}}
                    profiles[profile_id] = profile
                    display = {"id": display_id, "name": f"source-{number}-{operation}", "type": "PATH",
                               "transform": [1, 0, 0, 1, 0, 0], "dPath": "M0 0H10V10H0Z"}
                    displays.append(display)
                    mode["patches"][patch_id] = {"id": patch_id, "profileId": profile_id,
                        "overrides": {"power": 50 + number, "speed": 60 + number},
                        "material": {"materialId": f"custom-{number}", "paramSource": "custom"}}
                    mode["bindings"].append({"bindingId": f"binding-{operation}", "canvasId": "canvas",
                        "mode": "LASER_PLANE", "baseProfileId": profile_id, "patchIds": [patch_id], "displayIds": [display_id]})
                    mode["profileRefs"].append(profile_id)
                    expected[display["name"]] = (profile["values"], mode["patches"][patch_id], number)
                entries = {
                    ".format": b"v2", "meta/persistence-meta.json": b"{}",
                    "project.json": encode({"schemaMeta": {"format": "directory"}, "projectId": "source",
                        "activeCanvasId": "canvas", "activeDeviceId": "MD2-1",
                        "modules": {"canvases": ["canvas"], "devices": ["MD2-1"]}}),
                    "canvases/canvas.json": encode({"id": "canvas", "title": "Source",
                        "chunkLayout": {"displayCount": 2, "chunkCount": 1, "chunkIndexes": [0]}}),
                    "canvases/canvas/displays-0.json": encode({"canvasId": "canvas", "chunkIndex": 0, "displays": displays}),
                    "devices/device-MD2-1.json": encode({"id": "MD2-1", "deviceCode": "MD2", "power": [40],
                        "processing": {"canvas": {"id": "canvas", "activeMode": "LASER_PLANE", "modes": {"LASER_PLANE": mode}}}}),
                    "profiles.json": encode({"profiles": profiles}),
                }
                source = directory / f"source-{number}.xs"
                write_project(entries, source)
                originals[source] = source.read_bytes()
                placements.append({"file": source.name, "canvas": "canvas", "dx": 20 * number, "dy": -5 * number})
            layout = directory / "layout.json"
            layout.write_text(json.dumps({"name": "Combined", "canvases": {"Front": placements}}))
            with patch("xtool_project_cli.xtool_presets.load_defaults") as load_defaults, \
                    patch("xtool_project_cli.xtool_presets.apply_defaults") as apply_defaults:
                result = combine_layout(layout)
            load_defaults.assert_not_called()
            apply_defaults.assert_not_called()
            destination = directory / "combined.xs"
            write_project(result, destination)
            self.assertEqual(read_project(destination), result)
            canvas_id = json.loads(result["project.json"])["activeCanvasId"]
            canvas, displays = load_canvas(result, canvas_id)
            self.assertEqual(canvas["title"], "Front")
            self.assertEqual(len(displays), 4)
            profiles = json.loads(result["profiles.json"])["profiles"]
            mode = json.loads(result["devices/device-MD2-1.json"])["processing"][canvas_id]["modes"]["LASER_PLANE"]
            self.assertEqual(mode["data"], {"material": 123, "thickness": 4.1, "pathPlanning": "auto"})
            for display in displays:
                values, saved_patch, number = expected[display["name"]]
                binding = next(item for item in mode["bindings"] if display["id"] in item["displayIds"])
                self.assertEqual(profiles[binding["baseProfileId"]]["values"], values)
                current_patch = mode["patches"][binding["patchIds"][0]]
                self.assertEqual(current_patch["overrides"], saved_patch["overrides"])
                self.assertEqual(current_patch["material"], saved_patch["material"])
                self.assertEqual(display["transform"], [1, 0, 0, 1, 20 * number, -5 * number])
            for source, content in originals.items():
                self.assertEqual(source.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
