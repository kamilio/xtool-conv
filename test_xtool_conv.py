from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, ImageDraw

from xtool_conv import DPI, bitmap_path, convert, main, processing_operations, render_panel, vector_path


def square(identifier="square", transform=None, **extra):
    return {
        "id": identifier,
        "type": "PATH",
        "transform": transform or [1, 0, 0, 1, 0, 0],
        "dPath": "M0 0H10V10H0Z",
        **extra,
    }


def settings(assignments):
    profiles = {op: {"processingType": op} for op in set(assignments.values())}
    mode = {
        "bindings": [{"baseProfileId": op, "displayIds": [identifier]} for identifier, op in assignments.items()],
        "patches": {},
    }
    return mode, profiles


@contextmanager
def archive_with_image(image):
    png = BytesIO()
    image.save(png, format="PNG")
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("resources/test.png", png.getvalue())
    with ZipFile(data) as archive:
        yield archive


class RenderingTests(unittest.TestCase):
    def render(self, displays, assignments, canvas=None, archive=None):
        mode, profiles = settings(assignments)
        return render_panel(displays, canvas or {}, mode, profiles, archive)[0]

    def test_processing_fill_overrides_artwork_style_and_preserves_hole(self):
        shape = square(isFill=False, fillRule="evenodd", dPath="M0 0H10V10H0Z M3 3H7V7H3Z")
        image = self.render([shape], {"square": "FILL_VECTOR_ENGRAVING"})
        self.assertEqual(image.mode, "L")
        self.assertEqual(image.getpixel((35, 35)), 0)
        self.assertEqual(image.getpixel((83, 83)), 255)
        self.assertEqual(image.getpixel((0, 0)), 255)

    def test_cut_and_line_are_identical_outlines_even_if_artwork_is_filled(self):
        shape = square(isFill=True)
        cut = self.render([shape], {"square": "VECTOR_CUTTING"})
        score = self.render([shape], {"square": "VECTOR_ENGRAVING"})
        self.assertEqual(cut.tobytes(), score.tobytes())
        self.assertEqual(cut.getpixel((83, 83)), 255)
        self.assertLess(cut.getpixel((24, 60)), 50)

    def test_nonzero_fill_uses_winding_direction(self):
        shape = square(fillRule="nonzero", dPath="M0 0H10V10H0Z M3 3H7V7H3Z")
        filled = self.render([shape], {"square": "FILL_VECTOR_ENGRAVING"})
        self.assertEqual(filled.getpixel((83, 83)), 0)
        shape["dPath"] = "M0 0H10V10H0Z M3 3V7H7V3Z"
        hole = self.render([shape], {"square": "FILL_VECTOR_ENGRAVING"})
        self.assertEqual(hole.getpixel((83, 83)), 255)

    def test_affine_transform_and_saved_text_outlines(self):
        glyph = square(transform=[0, 2, -3, 0, 40, 20])
        text = {"type": "TEXT", "transform": [10, 0, 0, 10, 500, 500], "charJSONs": [glyph]}
        self.assertEqual(tuple(vector_path(text).computeTightBounds()), (10, 20, 40, 40))

    def test_circle_dimensions_already_include_scale(self):
        circle = {"type": "CIRCLE", "width": 4, "height": 6, "transform": [0, 0.001, -0.002, 0, 20, 30]}
        self.assertEqual(tuple(vector_path(circle).computeTightBounds()), (14, 30, 20, 34))

    def test_external_vector_geometry_matches_inline_paths_and_text(self):
        inline = square(dPath="M0 0H10V10H0Z M3 3H7V7H3Z", fillRule="evenodd")
        referenced = dict(inline)
        geometry = referenced.pop("dPath")
        referenced["vectorRef"] = {"bucketType": "svg", "originalField": "dPath", "vectorHash": "shape"}
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("vectors/svg/data-0.json", json.dumps({"entries": {}}))
            archive.writestr("vectors/svg/data-1.json", json.dumps({"entries": {"shape": geometry}}))
        with ZipFile(data) as archive:
            expected = self.render([inline], {"square": "FILL_VECTOR_ENGRAVING"})
            actual = self.render([referenced], {"square": "FILL_VECTOR_ENGRAVING"}, archive=archive)
            self.assertEqual(expected.tobytes(), actual.tobytes())
            text = {"type": "TEXT", "charJSONs": [referenced]}
            inline_text = {"type": "TEXT", "charJSONs": [inline]}
            self.assertEqual(bytes(vector_path(text, archive).serialize()), bytes(vector_path(inline_text).serialize()))
            referenced["vectorRef"]["vectorHash"] = "missing"
            with self.assertRaisesRegex(ValueError, "no saved dPath"):
                vector_path(referenced, archive)

    def test_curves_and_arcs(self):
        path = vector_path(square(dPath="M0 0 Q5 -10 10 0 C10 5 5 10 0 10 A5 5 0 0 1 0 0Z"))
        bounds = path.computeTightBounds()
        self.assertLess(bounds.left(), 0)
        self.assertLess(bounds.top(), 0)
        self.assertEqual(bounds.right(), 10)
        self.assertEqual(bounds.bottom(), 10)

    def test_bitmap_white_interiors_and_nearwhite_noise_are_not_engraved(self):
        source = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
        source.paste("black", (0, 0, 20, 20))
        source.paste((254, 254, 254, 255), (5, 5, 15, 15))
        source.paste("white", (20, 0, 30, 20))
        display = {"resourcePath": "resources/test.png", "originWidth": 40, "originHeight": 20,
                   "transform": [1, 0, 0, 1, 0, 0]}
        with archive_with_image(source) as archive:
            path = bitmap_path(display, archive)
        self.assertTrue(path.contains(2, 10))
        self.assertFalse(path.contains(10, 10))
        self.assertFalse(path.contains(25, 10))
        self.assertFalse(path.contains(35, 10))

    def test_matted_cutouts_preserve_pale_marks_holes_and_drop_isolated_specks(self):
        source = Image.new("RGBA", (30, 30))
        draw = ImageDraw.Draw(source)
        draw.ellipse((5, 5, 25, 25), fill=(255, 238, 231, 255))
        draw.ellipse((10, 10, 20, 20), fill=(0, 0, 0, 0))
        source.putpixel((1, 1), (255, 238, 231, 255))
        display = {"resourcePath": "resources/test.png", "originWidth": 30, "originHeight": 30,
                   "transform": [1, 0, 0, 1, 0, 0], "modifyData": {"name": "aiMatting"}}
        with archive_with_image(source) as archive:
            path = bitmap_path(display, archive)
        self.assertTrue(path.contains(7, 15))
        self.assertFalse(path.contains(15, 15))
        self.assertFalse(path.contains(1.5, 1.5))
        dark = Image.new("RGBA", source.size, "black")
        dark.putalpha(source.getchannel("A"))
        with archive_with_image(dark) as archive:
            dark_path = bitmap_path(display, archive)
        self.assertEqual(bytes(path.serialize()), bytes(dark_path.serialize()))

    def test_bitmap_null_modification_matches_absent_and_empty_metadata(self):
        source = Image.new("RGBA", (24, 16))
        source.paste("black", (2, 2, 12, 14))
        source.paste("white", (12, 2, 22, 14))
        original_pixels = source.tobytes()
        bitmap = {"id": "bitmap", "type": "BITMAP", "resourcePath": "resources/test.png",
                  "originWidth": 24, "originHeight": 16, "transform": [1, 0, 0, 1, 0, 0]}
        with archive_with_image(source) as archive:
            for inverted in (False, True):
                baseline = {**bitmap, "colorInverted": inverted}
                expected_path = bytes(bitmap_path(baseline, archive).serialize())
                expected_image = self.render([baseline], {"bitmap": "BITMAP_ENGRAVING"}, archive=archive)
                for metadata in ({}, {"modifyData": None}, {"modifyData": {}}):
                    with self.subTest(inverted=inverted, metadata=metadata):
                        display = {**baseline, **metadata}
                        original = deepcopy(display)
                        self.assertEqual(bytes(bitmap_path(display, archive).serialize()), expected_path)
                        image = self.render([display], {"bitmap": "BITMAP_ENGRAVING"}, archive=archive)
                        self.assertEqual(image.size, expected_image.size)
                        self.assertEqual(image.tobytes(), expected_image.tobytes())
                        self.assertEqual(display, original)
                matted = bitmap_path({**baseline, "modifyData": {"name": "aiMatting"}}, archive)
                if inverted:
                    self.assertEqual(bytes(matted.serialize()), expected_path)
                else:
                    self.assertTrue(matted.contains(7, 8))
                    self.assertTrue(matted.contains(17, 8))
                    self.assertNotEqual(bytes(matted.serialize()), expected_path)
        self.assertEqual(source.tobytes(), original_pixels)

    def test_edges_are_antialiased_but_fill_interiors_stay_black(self):
        image = self.render([square(dPath="M0 0L10 3L2 10Z")], {"square": "FILL_VECTOR_ENGRAVING"})
        values = {value for _, value in image.getcolors(256)}
        self.assertIn(0, values)
        self.assertIn(255, values)
        self.assertGreater(len(values), 2)
        self.assertEqual(image.getpixel((55, 55)), 0)

    def test_flipped_bitmap_and_white_cannot_erase_other_marks(self):
        source = Image.new("RGBA", (20, 10), "white")
        source.paste("black", (0, 0, 10, 10))
        bitmap = {"id": "bitmap", "type": "BITMAP", "originWidth": 2, "originHeight": 1,
                  "resourcePath": "resources/test.png", "transform": [-5, 0, 0, 10, 10, 0]}
        with archive_with_image(source) as archive:
            image = self.render([bitmap], {"bitmap": "BITMAP_ENGRAVING"}, archive=archive)
            self.assertEqual(image.getpixel((45, 60)), 255)
            self.assertEqual(image.getpixel((110, 60)), 0)
            both = self.render([square(), bitmap], {"square": "FILL_VECTOR_ENGRAVING", "bitmap": "BITMAP_ENGRAVING"}, archive=archive)
            self.assertEqual(both.getpixel((45, 60)), 0)

    def test_ignored_hidden_objects_layers_and_groups_are_excluded(self):
        displays = [square(), square("ignored"), square("hidden", visible=False),
                    square("layer", layerTag="hidden"), square("group", groupTags=["hidden"])]
        mode, profiles = settings({"square": "VECTOR_CUTTING"})
        mode["ignoredDisplayIds"] = ["ignored"]
        canvas = {"layerData": {"hidden": {"visible": False}}, "groupData": {"hidden": {"visible": False}}}
        image, counts = render_panel(displays, canvas, mode, profiles, None)
        self.assertEqual(sum(counts.values()), 1)
        self.assertIsNotNone(image)

    def test_profile_patches_and_shadow_bindings(self):
        mode, profiles = settings({"square": "VECTOR_CUTTING"})
        mode["patches"]["patch"] = {"overrides": {"processingType": "FILL_VECTOR_ENGRAVING", "power": 0}}
        mode["bindings"][0]["patchIds"] = ["patch"]
        mode["bindings"].append({"shadowOf": "saved-choice", "displayIds": ["square"]})
        self.assertEqual(processing_operations(mode, profiles), {"square": {"FILL_VECTOR_ENGRAVING"}})

    def test_power_and_display_colors_do_not_change_output(self):
        mode, profiles = settings({"square": "FILL_VECTOR_ENGRAVING"})
        original, _ = render_panel([square()], {}, mode, profiles, None)
        profiles["FILL_VECTOR_ENGRAVING"]["values"] = {"power": 0, "speed": 9999, "repeat": 20}
        changed, _ = render_panel([square(alpha=0.1, fillColor="white", lineColor=123)], {}, mode, profiles, None)
        self.assertEqual(original.tobytes(), changed.tobytes())

    def test_missing_operations_and_unsupported_geometry_fail(self):
        with self.assertRaisesRegex(ValueError, "No laser operation"):
            self.render([square()], {})
        with self.assertRaisesRegex(ValueError, "Unsupported vector type"):
            self.render([square(type="UNKNOWN")], {"square": "VECTOR_CUTTING"})

    def test_fixed_viewport_preserves_shared_origin_scale_and_transforms(self):
        mode, profiles = settings({"square": "FILL_VECTOR_ENGRAVING", "extra": "FILL_VECTOR_ENGRAVING"})
        # Same rectangle, once rotated and once mirrored, with different overall bounds.
        front = [square(transform=[0, 1, -1, 0, 5, 2])]
        reverse = [square(transform=[-1, 0, 0, 1, 5, 2]), square("extra", transform=[1, 0, 0, 1, 20, 15])]
        original = deepcopy((front, reverse))
        viewport = (-10, -5, 50, 35)
        first, _ = render_panel(front, {}, mode, profiles, None, viewport=viewport)
        second, _ = render_panel(reverse, {}, mode, profiles, None, viewport=viewport)
        scale = DPI / 25.4
        self.assertEqual(first.size, (math.ceil(50 * scale), math.ceil(35 * scale)))
        self.assertEqual(first.size, second.size)
        # The shared rectangle must cover exactly the same pixels, despite the extra shape.
        region = (0, 0, math.floor(25 * scale), first.height)
        self.assertEqual(first.crop(region).tobytes(), second.crop(region).tobytes())
        self.assertEqual(first.getpixel((round(10 * scale), round(12 * scale))), 0)
        self.assertEqual(first.getpixel((round(35 * scale), round(25 * scale))), 255)
        self.assertEqual(second.getpixel((round(35 * scale), round(25 * scale))), 0)
        self.assertEqual((front, reverse), original)

    def test_fixed_viewport_clips_without_margin_and_can_show_blank_canvas(self):
        mode, profiles = settings({"square": "FILL_VECTOR_ENGRAVING"})
        image, _ = render_panel([square()], {}, mode, profiles, None, viewport=(5, 5, 25.4, 25.4))
        self.assertEqual(image.size, (300, 300))
        self.assertEqual(image.getpixel((0, 0)), 0)
        self.assertEqual(image.getpixel((58, 58)), 0)
        self.assertEqual(image.getpixel((60, 60)), 255)
        for displays in ([], [square(transform=[1, 0, 0, 1, 100, 100])], [square(visible=False)]):
            image, _ = render_panel(displays, {}, mode, profiles, None, viewport=(0, 0, 25.4, 25.4))
            self.assertEqual(image.size, (300, 300))
            self.assertEqual(image.getextrema(), (255, 255))

    def test_invalid_viewports_fail_before_rendering(self):
        mode, profiles = settings({})
        for viewport in ((0, 0, 0, 1), (0, 0, 1, -1), (float("nan"), 0, 1, 1),
                         (0, 0, float("inf"), 1), (0, 0, 1), (0, 0, 1e308, 1)):
            with self.subTest(viewport=viewport), self.assertRaisesRegex(ValueError, "Viewport|too large"):
                render_panel([], {}, mode, profiles, None, viewport=viewport)

    def test_archive_multiple_panels_and_chunks(self):
        mode, profiles = settings({"square": "FILL_VECTOR_ENGRAVING"})
        project = {"schemaMeta": {"format": "directory"}, "activeDeviceId": "test", "modules": {"canvases": ["one", "two"]}}
        device = {"processing": {cid: {"activeMode": "LASER_PLANE", "modes": {"LASER_PLANE": mode}} for cid in ["one", "two"]}}
        # Keep all temporary data in the project, never the system temp directory.
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            directory = Path(directory)
            source = directory / "sample.xs"
            with ZipFile(source, "w") as archive:
                for name, value in {"project.json": project, "profiles.json": {"profiles": profiles}, "devices/device-test.json": device}.items():
                    archive.writestr(name, json.dumps(value))
                for cid in ["one", "two"]:
                    archive.writestr(f"canvases/{cid}.json", json.dumps({"chunkLayout": {"chunkIndexes": [0, 1]}}))
                    archive.writestr(f"canvases/{cid}/displays-0.json", json.dumps({"displays": []}))
                    archive.writestr(f"canvases/{cid}/displays-1.json", json.dumps({"displays": [square()]}))
            results = convert(source, directory / "output")
            self.assertEqual([p.name for p in results], ["sample-panel-1.png", "sample-panel-2.png"])
            for result in results:
                with Image.open(result) as image:
                    self.assertEqual(image.mode, "L")
                    self.assertAlmostEqual(image.info["dpi"][0], 300, places=1)
            before = source.read_bytes()
            selected = convert(source, directory / "selected", canvas_id="two", viewport=(-5, -5, 25.4, 25.4))
            self.assertEqual([p.name for p in selected], ["sample-panel-2.png"])
            self.assertEqual(list((directory / "selected").iterdir()), selected)
            with Image.open(selected[0]) as image:
                self.assertEqual(image.size, (300, 300))
                self.assertEqual(image.getpixel((118, 118)), 0)
            with self.assertRaisesRegex(ValueError, "Unknown canvas ID.*Available: one, two"):
                convert(source, directory / "missing", canvas_id="missing")
            self.assertFalse((directory / "missing").exists())
            with patch.object(sys, "argv", ["xtool-conv", str(source), "-o", str(directory / "cli"),
                                            "--canvas", "two", "--viewport", "-5", "-5", "25.4", "25.4"]):
                self.assertEqual(main(), 0)
            with Image.open(directory / "cli" / "sample-panel-2.png") as actual, Image.open(selected[0]) as expected:
                self.assertEqual(actual.tobytes(), expected.tobytes())
            self.assertEqual(source.read_bytes(), before)

    def test_canvas_selection_skips_unselected_geometry_and_rejects_hidden_canvas(self):
        mode, profiles = settings({"square": "FILL_VECTOR_ENGRAVING"})
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            directory = Path(directory)
            source = directory / "sample.xs"
            with ZipFile(source, "w") as archive:
                archive.writestr("project.json", json.dumps({"schemaMeta": {"format": "directory"},
                    "activeDeviceId": "test", "modules": {"canvases": ["unsupported", "chosen", "hidden"]}}))
                archive.writestr("profiles.json", json.dumps({"profiles": profiles}))
                archive.writestr("devices/device-test.json", json.dumps({"processing": {
                    "chosen": {"activeMode": "LASER_PLANE", "modes": {"LASER_PLANE": mode}}}}))
                archive.writestr("canvases/hidden.json", json.dumps({"hidden": True}))
                archive.writestr("canvases/chosen.json", json.dumps({"chunkLayout": {"chunkIndexes": [0]}}))
                archive.writestr("canvases/chosen/displays-0.json", json.dumps({"displays": [square()]}))
            results = convert(source, directory / "output", canvas_id="chosen")
            self.assertEqual([p.name for p in results], ["sample-panel-2.png"])
            with self.assertRaisesRegex(ValueError, "Selected canvas 'hidden' is hidden"):
                convert(source, directory / "hidden", canvas_id="hidden", viewport=(0, 0, 10, 10))


if __name__ == "__main__":
    unittest.main()
