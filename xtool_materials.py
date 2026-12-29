"""Manage the signed-in Studio account's cloud material library."""


import json
from xtool_cloud import request, studio_session


API = "https://xcs-api.xtool.com/easy-set"


def _id(value, *, allow_zero=False):
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise ValueError("Use a numeric material ID from list (0 is only valid for unattached presets)")
    return value


def _names(material):
    name = material.get("name")
    return list(name.values()) if isinstance(name, dict) else [name]


class Materials:
    def __init__(self, token=None):
        self.token = token

    def api(self, path, *, method="GET", data=None):
        if self.token is None:
            self.token = studio_session()
        body = None if data is None else json.dumps(data, allow_nan=False).encode()
        try:
            response = json.loads(request(API + path, method=method, data=body, headers={
                "uToken": self.token, "Content-Type": "application/json", "Lang": "en",
            }))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("xTool material API returned invalid JSON") from None
        if not isinstance(response, dict) or type(response.get("code")) is not int:
            raise ValueError("xTool material API returned an invalid response")
        if response["code"] != 0:
            raise ValueError(f"xTool material API error {response['code']}")
        if "data" not in response:
            raise ValueError("xTool material API response is missing data")
        return response["data"]

    def list(self, query=""):
        # Studio's management dialog uses this complete, unpaginated list.
        items = self.api("/v2/studio/u-material/export/list")
        if (not isinstance(items, list) or any(not isinstance(item, dict)
                or type(item.get("id")) is not int or item["id"] <= 0 for item in items)
                or len({item["id"] for item in items}) != len(items)):
            raise ValueError("xTool returned an invalid material list")
        return [item for item in items if any(isinstance(name, str) and query.casefold() in name.casefold()
                                              for name in _names(item))] if query else items

    def show(self, material_id):
        _id(material_id)
        # Do not filter by device here: metadata edits must retain all devices' presets.
        material = self.api(f"/v1/studio/u-material/{material_id}")
        if (not isinstance(material, dict) or type(material.get("id")) is not int
                or material["id"] != material_id or not isinstance(material.get("paraSettings"), list)
                or any(not isinstance(preset, dict) or type(preset.get("id")) is not int
                       or preset["id"] <= 0 for preset in material["paraSettings"])
                or len({preset["id"] for preset in material["paraSettings"]}) != len(material["paraSettings"])):
            raise ValueError("Material detail does not match the requested ID or is incomplete")
        return material

    def presets(self, material_id=0, *, device="MD2"):
        _id(material_id, allow_zero=True)
        result = self.api("/v2/studio/get/material/process-plan", method="POST", data={
            "channel": "xtool", "materialId": material_id, "device": device,
        })
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise ValueError("xTool returned an invalid preset list")
        return result
