"""Synthetic material records and mocked HTTP only, with no account fixtures."""

from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
import io
import json
import unittest
from unittest.mock import patch

from xtool_materials import API, Materials, main


def material():
    return {
        "id": 123, "rawMaterialId": 123, "recordId": 987,
        "name": "Example", "nameMulti": {"en": "Example", "zh": "示例"},
        "createdByXtool": False, "thickness": 3, "remark": "Keep these notes",
        "shareUsageStats": False, "image": "", "precautionCodes": ["example"],
        "categoryCode": "wood", "annotations": [{"type": "test", "value": "synthetic"}],
        "paraSettings": [{
            "id": identity, "name": "Example settings", "deviceCode": device,
            "laserPowerCode": power, "processingModeCode": mode, "processingTypeCode": "VECTOR_CUTTING",
            "rawData": {"power": 20, "speed": 10, "repeat": 2, "enableKerf": True, "kerfDistance": 0.1},
            "power": 20, "speed": 10, "repeat": 2,
            "isDefault": True, "source": "editor", "createdAt": 1, "updatedAt": 2,
            "matrixInfo": None, "xcsFile": {"name": "", "url": ""},
        } for identity, device, power, mode in ((201, "MD2", "40", "LASER_PLANE"),
                                                (202, "MD1", "20", "LASER_CYLINDER"))],
    }


class MaterialTests(unittest.TestCase):
    def setUp(self):
        self.record = material()
        self.calls = []
        self.library = Materials(token="dummy-material-test-token")
        self.mock = patch.object(self.library, "api", side_effect=self.server).start()
        self.addCleanup(patch.stopall)

    def server(self, path, *, method="GET", data=None):
        self.calls.append((path, method, deepcopy(data)))
        if path == "/v2/studio/u-material/export/list":
            return [] if self.record is None else [{"id": self.record["id"], "name": self.record["nameMulti"],
                                                   "rawMaterialId": self.record["rawMaterialId"]}]
        if path == "/v1/studio/u-material/123":
            return deepcopy(self.record)
        if path == "/v2/studio/u-material":
            renamed = self.record is not None and self.record["name"] != data["name"]
            self.record = deepcopy(data)
            self.record.update(id=123, rawMaterialId=123, recordId=987)
            if self.record.get("thickness") == 3.175:
                self.record["thickness"] = 3.18
            for preset in self.record["paraSettings"]:
                if "id" not in preset:
                    preset.update(id=300, createdAt=1, updatedAt=1, power=preset["rawData"]["power"])
                # Detail responses mirror these rawData values at the top level.
                for key in ("power", "speed"):
                    if key in preset:
                        preset[key] = preset["rawData"][key]
                preset["updatedAt"] += 1
            self.record["paraSettings"].reverse()
            self.record["nameMulti"].setdefault("zh", self.record["name"])
            if renamed:
                self.record["nameMulti"]["zh"] = "Regenerated translation"
            return {"id": 123, "paras": [p["id"] for p in self.record["paraSettings"]]}
        if path == "/v1/studio/u-material/batch-delete":
            self.record = None
            return None
        if path == "/v2/studio/get/material/process-plan":
            return [{"id": 201, "rawData": {"power": 20, "speed": 10, "repeat": 2},
                     "deviceMode": {"code": "MD2"}, "laserPower": {"code": "40"},
                     "laserSource": {"code": "blue"}, "processingMode": {"code": "LASER_PLANE"},
                     "processingType": {"code": "VECTOR_CUTTING"}, "processHead": {"code": "LASER"}}]
        raise AssertionError(path)

    def writes(self):
        return [call for call in self.calls if call[0] in (
            "/v2/studio/u-material", "/v1/studio/u-material/batch-delete")]

    def test_list_filters_all_languages_and_retains_native_fields(self):
        self.assertEqual(self.library.list("EXAM")[0]["rawMaterialId"], 123)
        self.assertEqual(len(self.library.list("示例")), 1)
        self.assertEqual(self.library.list("missing"), [])

    def test_show_retains_all_devices_and_raw_preset_values(self):
        self.assertEqual(self.library.show(123), material())
        self.assertEqual(self.calls, [("/v1/studio/u-material/123", "GET", None)])

    def test_presets_zero_is_read_only_and_retains_native_values(self):
        self.assertEqual(self.library.presets()[0]["rawData"]["repeat"], 2)
        self.assertEqual(self.calls[-1], ("/v2/studio/get/material/process-plan", "POST", {
            "channel": "xtool", "materialId": 0, "device": "MD2"}))
        self.assertEqual(self.writes(), [])

    def test_create_uses_native_sentinel_and_no_invented_processing_values(self):
        result = self.library.create("New example", thickness=6.35, remark="Synthetic notes")
        self.assertEqual(result["id"], 123)
        body = self.writes()[0][2]
        self.assertEqual(body["materialId"], -1)
        self.assertEqual(body["channel"], "user")
        self.assertEqual(body["paraSettings"], [])
        self.assertEqual(body["delParas"], [])
        self.assertFalse(body["shareUsageStats"])
        self.assertEqual(body["thickness"], 6.35)

    def test_rename_accepts_regenerated_translations_and_preserves_presets_and_metadata(self):
        original = deepcopy(self.record)
        saved = self.library.update(123, name="Renamed", thickness=4.5, remark="")
        body = self.writes()[0][2]
        self.assertEqual(body["paraSettings"], original["paraSettings"])
        self.assertEqual(body["annotations"], original["annotations"])
        self.assertEqual(body["precautionCodes"], original["precautionCodes"])
        self.assertEqual(body["nameMulti"], {"en": "Renamed"})
        self.assertEqual(saved["nameMulti"]["zh"], "Regenerated translation")
        self.assertEqual(body["materialId"], 123)
        self.assertEqual(body["delParas"], [])
        self.assertEqual(saved["thickness"], 4.5)
        self.assertEqual(saved["remark"], "")
        self.assertEqual([call[0] for call in self.calls].count("/v1/studio/u-material/123"), 3)

    def test_material_thickness_readback_accepts_server_two_decimal_rounding(self):
        saved = self.library.create("Eighth inch", thickness=3.175)
        self.assertEqual(saved["thickness"], 3.18)
        self.assertEqual(self.writes()[0][2]["thickness"], 3.175)

    def test_add_preset_clones_native_context_and_changes_only_requested_values(self):
        previous = deepcopy(self.record["paraSettings"])
        saved = self.library.add_preset(123, "Cut", source_id=201, power=70, speed=15)
        payload = self.writes()[0][2]
        self.assertEqual(payload["paraSettings"][:-1], previous)
        preset = payload["paraSettings"][-1]
        self.assertNotIn("id", preset)
        self.assertEqual(preset["rawData"], {"power": 70, "speed": 15, "repeat": 2})
        self.assertEqual(preset["processingTypeCode"], "VECTOR_CUTTING")
        self.assertEqual(preset["laserPowerCode"], "40")
        self.assertEqual(len(saved["paraSettings"]), 3)

    def test_add_preset_rejects_duplicate_name_bad_values_and_missing_source(self):
        for power, speed in [(101, 15), (-1, 15), (70, 0), (True, 15), (70, float('nan'))]:
            with self.subTest(power=power, speed=speed), self.assertRaises(ValueError):
                self.library.add_preset(123, "Cut", source_id=201, power=power, speed=speed)
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.library.add_preset(123, "Example settings", source_id=201, power=70, speed=15)
        with self.assertRaisesRegex(ValueError, 'source preset'):
            self.library.add_preset(123, "Cut", source_id=999, power=70, speed=15)
        self.assertEqual(self.writes(), [])

    def test_update_preset_preserves_ids_translations_metadata_and_other_devices(self):
        # Exercise power-only, speed-only and combined edits against the whole record.
        for changes in ({"power": 75}, {"speed": 15}, {"power": 0, "speed": 15}):
            with self.subTest(changes=changes):
                self.record = material()
                self.calls.clear()
                original = deepcopy(self.record)
                saved = self.library.update_preset(123, 201, **changes)
                expected = deepcopy(original)
                expected["paraSettings"][0]["rawData"].update(changes)
                expected["paraSettings"][0].update(changes)
                expected.update(materialId=123, channel="user", deviceCode="MD2", delParas=[])
                self.assertEqual(self.writes()[0][2], expected)
                self.assertEqual(len(self.writes()), 1)
                for preset in expected["paraSettings"]:
                    preset["updatedAt"] += 1
                expected["paraSettings"].reverse()
                self.assertEqual(saved, expected)

    def test_update_preset_rejects_bad_values_before_network(self):
        for changes in ({}, {"power": -1}, {"power": 101}, {"power": True},
                        {"power": "75"}, {"power": float("nan")}, {"power": float("inf")},
                        {"speed": 0}, {"speed": -1}, {"speed": True}, {"speed": "15"},
                        {"speed": float("nan")}, {"speed": float("inf")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.library.update_preset(123, 201, **changes)
        for identity in (0, -1, True, "201"):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                self.library.update_preset(123, identity, power=75)
        self.assertEqual(self.calls, [])

    def test_update_preset_rejects_missing_wrong_device_and_malformed_preset(self):
        for identity in (999, 202):
            with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, "Cannot find"):
                self.library.update_preset(123, identity, power=75)
        self.record["paraSettings"][0]["rawData"] = "{}"
        with self.assertRaisesRegex(ValueError, "rawData"):
            self.library.update_preset(123, 201, power=75)
        self.assertEqual(self.writes(), [])

    def test_update_preset_noop_does_not_save(self):
        self.assertEqual(self.library.update_preset(123, 201, power=20), self.record)
        self.assertEqual(self.writes(), [])

    def test_update_preset_does_not_invent_missing_mirrors(self):
        for key in ("power", "speed"):
            del self.record["paraSettings"][0][key]
        self.library.update_preset(123, 201, power=75, speed=15)
        preset = self.writes()[0][2]["paraSettings"][0]
        self.assertNotIn("power", preset)
        self.assertNotIn("speed", preset)

    def test_preset_mismatch_reports_changed_missing_and_unknown_fields(self):
        def corrupt(path, **kwargs):
            result = self.server(path, **kwargs)
            if path == "/v2/studio/u-material":
                preset = next(p for p in self.record["paraSettings"] if p["id"] == 201)
                preset["power"] = 20
                preset["rawData"]["speed"] = 99
                del preset["matrixInfo"]
                preset["unknownServerField"] = {"value": None}
            return result
        self.mock.side_effect = corrupt
        with self.assertRaisesRegex(ValueError, "saved but verification failed") as error:
            self.library.update_preset(123, 201, power=75)
        details = str(error.exception).split("Saved material presets did not match: ", 1)[1]
        differences, _ = json.JSONDecoder().raw_decode(details)
        self.assertCountEqual(differences, [
            {"path": ["paraSettings", 201, "power"], "expected": 75, "actual": 20},
            {"path": ["paraSettings", 201, "rawData", "speed"], "expected": 10, "actual": 99},
            {"path": ["paraSettings", 201, "matrixInfo"], "expected": None, "actualMissing": True},
            {"path": ["paraSettings", 201, "unknownServerField"], "expectedMissing": True,
             "actual": {"value": None}},
        ])
        self.assertEqual(len(self.writes()), 1)

    def test_preset_mismatch_reports_removed_and_unexpected_ids(self):
        for removed in (True, False):
            self.record = material()
            self.calls.clear()
            def corrupt(path, **kwargs):
                result = self.server(path, **kwargs)
                if path == "/v2/studio/u-material":
                    if removed:
                        self.record["paraSettings"].pop()
                    else:
                        self.record["paraSettings"].append({"id": 999, "rawData": {"power": 1}})
                return result
            self.mock.side_effect = corrupt
            with self.subTest(removed=removed), self.assertRaises(ValueError) as error:
                self.library.update_preset(123, 201, power=75)
            details = str(error.exception).split("Saved material presets did not match: ", 1)[1]
            differences, _ = json.JSONDecoder().raw_decode(details)
            if removed:
                self.assertEqual(differences[0]["path"], ["paraSettings", 201])
                self.assertTrue(differences[0]["actualMissing"])
            else:
                self.assertEqual(differences, {"unexpectedPresets": [{"id": 999, "rawData": {"power": 1}}]})
            self.assertEqual(len(self.writes()), 1)

    def test_update_preset_readback_detects_translation_loss(self):
        def corrupt(path, **kwargs):
            result = self.server(path, **kwargs)
            if path == "/v2/studio/u-material":
                del self.record["nameMulti"]["zh"]
            return result
        self.mock.side_effect = corrupt
        with self.assertRaisesRegex(ValueError, "saved but verification failed: Saved material translations"):
            self.library.update_preset(123, 201, power=75)
        self.assertEqual(len(self.writes()), 1)

    def test_noop_does_not_save(self):
        self.assertEqual(self.library.update(123, thickness=3), self.record)
        self.assertEqual(self.library.update(123, name="Example"), self.record)
        self.assertEqual(self.writes(), [])

    def test_delete_uses_list_id_not_internal_record_id_and_verifies_removal(self):
        self.assertEqual(self.library.delete(123), {"id": 123, "deleted": True})
        self.assertEqual(self.writes()[0][2], {"ids": [123]})
        self.assertEqual(self.calls[-1][0], "/v2/studio/u-material/export/list")

    def test_invalid_values_fail_before_auth_or_network(self):
        for value in (0, -1, True, float("inf"), float("nan"), "3"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.library.update(123, thickness=value)
        for value in ("", " ", None, 5):
            with self.subTest(name=value), self.assertRaises(ValueError):
                self.library.create(value)
        for value in (0, -1, True, "123"):
            with self.subTest(id=value), self.assertRaises(ValueError):
                self.library.delete(value)
        with self.assertRaisesRegex(ValueError, "Specify"):
            self.library.update(123)
        self.assertEqual(self.calls, [])

    def test_duplicate_name_refused(self):
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.library.create("eXample")
        self.assertEqual(self.writes(), [])

    def test_unknown_and_official_materials_cannot_be_changed(self):
        for operation in (lambda: self.library.update(999, remark="x"), lambda: self.library.delete(999),
                          lambda: self.library.update_preset(999, 201, power=75)):
            with self.assertRaisesRegex(ValueError, "not in your"):
                operation()
        self.record["createdByXtool"] = True
        for operation in (lambda: self.library.update(123, remark="x"), lambda: self.library.delete(123),
                          lambda: self.library.update_preset(123, 201, power=75)):
            with self.assertRaisesRegex(ValueError, "user-created"):
                operation()
        self.assertEqual(self.writes(), [])

    def test_malformed_and_mismatched_detail_refused(self):
        for invalid in (None, [], {}, {**material(), "id": 999}, {**material(), "paraSettings": [None]},
                        {**material(), "paraSettings": [{"id": True}]},
                        {**material(), "paraSettings": [{"id": 1}, {"id": 1}]}):
            self.mock.side_effect = None
            self.mock.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "detail"):
                self.library.show(123)

    def test_malformed_lists_refused(self):
        for invalid in (None, {}, [None], [{"id": True}], [{"id": -1}], [{"id": 1}, {"id": 1}]):
            self.mock.side_effect = None
            self.mock.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "list"):
                self.library.list()

    def test_concurrent_change_stops_update_and_delete(self):
        for operation in (lambda: self.library.update(123, thickness=4), lambda: self.library.delete(123),
                          lambda: self.library.update_preset(123, 201, power=75)):
            reads = 0
            def racing(path, **kwargs):
                nonlocal reads
                if path == "/v1/studio/u-material/123":
                    reads += 1
                    if reads == 2:
                        self.record["remark"] = "Concurrent change"
                return self.server(path, **kwargs)
            self.record = material()
            self.mock.side_effect = racing
            with self.assertRaisesRegex(ValueError, "changed while"):
                operation()
        self.assertEqual(self.writes(), [])

    def test_lost_save_response_is_not_retried(self):
        def lost(path, **kwargs):
            result = self.server(path, **kwargs)
            if path == "/v2/studio/u-material":
                raise ValueError("Connection interrupted")
            return result
        self.mock.side_effect = lost
        with self.assertRaisesRegex(ValueError, "may have completed"):
            self.library.update(123, remark="Saved despite lost reply")
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.record["remark"], "Saved despite lost reply")

    def test_readback_detects_lost_preset_or_changed_value(self):
        for key in ("rawData", "id", "name", "deviceCode"):
            self.record = material()
            def corrupt(path, **kwargs):
                result = self.server(path, **kwargs)
                if path == "/v2/studio/u-material":
                    if key == "rawData":
                        self.record["paraSettings"][0][key]["speed"] = 999
                    elif key == "id":
                        self.record["paraSettings"].pop()
                    else:
                        self.record["paraSettings"][0][key] = "changed"
                return result
            self.mock.side_effect = corrupt
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "saved but verification failed"):
                self.library.update(123, remark="New notes")

    def test_unverified_deletion_is_reported(self):
        def not_deleted(path, **kwargs):
            if path == "/v1/studio/u-material/batch-delete":
                return None
            return self.server(path, **kwargs)
        self.mock.side_effect = not_deleted
        with self.assertRaisesRegex(ValueError, "could not be verified"):
            self.library.delete(123)


class ApiAndCliTests(unittest.TestCase):
    def test_http_contract_and_sanitized_errors(self):
        library = Materials(token="dummy-material-test-token")
        with patch("xtool_materials.request", return_value=b'{"code":0,"data":[]}') as req:
            self.assertEqual(library.presets(), [])
            self.assertEqual(req.call_args.args[0], API + "/v2/studio/get/material/process-plan")
            self.assertEqual(req.call_args.kwargs["headers"]["uToken"], "dummy-material-test-token")
            self.assertEqual(json.loads(req.call_args.kwargs["data"])["materialId"], 0)
        for response in (b'not JSON', b'[]', b'{"code":true}', b'{"code":0}',
                         b'{"code":401,"message":"dummy-private-response"}'):
            with self.subTest(response=response), patch("xtool_materials.request", return_value=response), self.assertRaises(ValueError) as error:
                library.list()
            self.assertNotIn("dummy-private-response", str(error.exception))

    def test_cli_returns_json_and_dispatches_without_network(self):
        with patch("xtool_materials.Materials") as cls:
            for args, method, expected in ((["list", "wood"], "list", ["wood"]),
                                            (["show", "123"], "show", [123]),
                                            (["delete", "123"], "delete", [123])):
                getattr(cls.return_value, method).return_value = {"example": True}
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(out.getvalue()), {"example": True})
                self.assertEqual(list(getattr(cls.return_value, method).call_args.args), expected)
            cls.return_value.create.return_value = {"id": 123}
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["create", "New", "--thickness", "4", "--device", "MD1"]), 0)
            cls.return_value.create.assert_called_once_with("New", thickness=4, remark="", device="MD1")

    def test_bad_cli_input_does_not_load_session(self):
        with patch("xtool_materials.studio_session") as session, redirect_stderr(io.StringIO()) as out:
            self.assertEqual(main(["update", "123", "--thickness", "nan"]), 1)
            self.assertIn("finite positive", out.getvalue())
            session.assert_not_called()

    def test_update_preset_cli_dispatches_optional_values(self):
        with patch("xtool_materials.Materials") as cls:
            cls.return_value.update_preset.return_value = {"id": 123}
            for args, expected in ((["--power", "75"], {"power": 75, "speed": None, "device": "MD2"}),
                                   (["--speed", "15", "--device", "MD1"],
                                    {"power": None, "speed": 15, "device": "MD1"})):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(["update-preset", "123", "201", *args]), 0)
                cls.return_value.update_preset.assert_called_with(123, 201, **expected)
                self.assertEqual(json.loads(out.getvalue()), {"id": 123})

    def test_update_preset_cli_without_changes_does_not_load_session(self):
        with patch("xtool_materials.studio_session") as session, redirect_stderr(io.StringIO()) as out:
            self.assertEqual(main(["update-preset", "123", "201"]), 1)
            self.assertIn("Specify power or speed", out.getvalue())
            session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
