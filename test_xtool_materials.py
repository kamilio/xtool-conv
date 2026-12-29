"""Synthetic material records and mocked HTTP only, with no account fixtures."""


from copy import deepcopy
import json
import unittest
from unittest.mock import patch
from xtool_materials import API, Materials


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
        if path == "/v2/studio/get/material/process-plan":
            return [{"id": 201, "rawData": {"power": 20, "speed": 10, "repeat": 2}}]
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


if __name__ == "__main__":
    unittest.main()
