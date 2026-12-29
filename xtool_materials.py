"""Manage the signed-in Studio account's cloud material library."""

import argparse
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
import json
import math
import sys

from xtool_cloud import request, studio_session


API = "https://xcs-api.xtool.com/easy-set"


def _id(value, *, allow_zero=False):
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise ValueError("Use a numeric material ID from list (0 is only valid for unattached presets)")
    return value


def _changes(name=None, thickness=None, remark=None):
    result = {}
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Material name must not be empty")
        result["name"] = name
    if thickness is not None:
        if type(thickness) not in (int, float) or not math.isfinite(thickness) or thickness <= 0:
            raise ValueError("Thickness must be a finite positive number in millimeters")
        result["thickness"] = thickness
    if remark is not None:
        if not isinstance(remark, str):
            raise ValueError("Remark must be text")
        result["remark"] = remark
    return result


def _names(material):
    name = material.get("name")
    return list(name.values()) if isinstance(name, dict) else [name]


def _differences(expected, actual, path):
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in expected.keys() | actual.keys():
            if key not in actual:
                yield {"path": [*path, key], "expected": expected[key], "actualMissing": True}
            elif key not in expected:
                yield {"path": [*path, key], "expectedMissing": True, "actual": actual[key]}
            else:
                yield from _differences(expected[key], actual[key], [*path, key])
    elif expected != actual:
        yield {"path": path, "expected": expected, "actual": actual}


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

    def _owned(self, material_id):
        _id(material_id)
        if not any(item["id"] == material_id for item in self.list()):
            raise ValueError("Material is not in your cloud library. Use list to confirm its ID")
        material = self.show(material_id)
        if material.get("createdByXtool") is not False:
            raise ValueError("Only user-created materials can be changed with this command")
        return material

    def _unique_name(self, name, exclude=None):
        if any(item["id"] != exclude and any(isinstance(n, str) and n.casefold() == name.casefold()
               for n in _names(item)) for item in self.list()):
            raise ValueError("A material with this name already exists. Use its ID to update it")

    def _save(self, payload):
        # Match Studio's v2 save payload. No automatic retry after an uncertain write.
        try:
            result = self.api("/v2/studio/u-material", method="POST", data=payload)
            if not isinstance(result, dict) or type(result.get("id")) is not int or result["id"] <= 0:
                raise ValueError("Material save response is missing its ID")
            if payload["materialId"] != -1 and result["id"] != payload["materialId"]:
                raise ValueError("Material save response has the wrong ID")
        except ValueError as error:
            raise ValueError(f"{error}. The save may have completed. Inspect list/show before retrying") from None
        try:
            saved = self.show(result["id"])
            for key in ("name", "thickness", "remark", "image", "precautionCodes",
                        "categoryCode", "secondCategoryCode", "color", "brandSupplier", "saleUrl",
                        "annotations", "shareUsageStats"):
                expected = payload.get(key)
                if key == "thickness" and expected is not None:
                    # The service stores millimeters with two decimal places.
                    expected = float(Decimal(str(expected)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
                if key in payload and saved.get(key) != expected:
                    raise ValueError(f"Saved material {key} did not match")
            if (not isinstance(saved.get("nameMulti"), dict) or any(
                    saved["nameMulti"].get(key) != value for key, value in payload.get("nameMulti", {}).items())):
                raise ValueError("Saved material translations did not match")
            # The service may update timestamps when saving unchanged parameter records.
            def settings(records):
                return {record["id"]: {k: v for k, v in record.items() if k not in ("createdAt", "updatedAt")}
                        for record in records}
            existing = [record for record in payload["paraSettings"] if record.get("id")]
            existing_ids = {record["id"] for record in existing}
            retained = [record for record in saved["paraSettings"] if record["id"] in existing_ids]
            differences = list(_differences(settings(existing), settings(retained), ["paraSettings"]))
            if differences:
                raise ValueError("Saved material presets did not match: " + json.dumps(differences, ensure_ascii=False))
            added = [record for record in saved["paraSettings"] if record["id"] not in existing_ids]
            for record in payload["paraSettings"]:
                if record.get("id"):
                    continue
                matches = [item for item in added if all(item.get(k) == v for k, v in record.items())]
                if len(matches) != 1:
                    raise ValueError("Saved material presets did not match: " + json.dumps({
                        "expectedNewPreset": record, "savedNewPresets": added,
                        "matchingIds": [item["id"] for item in matches],
                    }, ensure_ascii=False))
                added.remove(matches[0])
            if added:
                raise ValueError("Saved material presets did not match: " + json.dumps({
                    "unexpectedPresets": added,
                }, ensure_ascii=False))
        except ValueError as error:
            raise ValueError(f"Material {result['id']} was saved but verification failed: {error}. "
                             "Inspect it with show before retrying") from None
        return saved

    def create(self, name, *, thickness=None, remark="", device="MD2"):
        if name is None:
            raise ValueError("Material name must not be empty")
        changes = _changes(name, thickness, remark)
        self._unique_name(name)
        return self._save({
            "materialId": -1, "channel": "user", "createdByXtool": False,
            "nameMulti": {"en": name}, "image": "", "precautionCodes": [],
            "category": "", "categoryCode": "", "secondCategoryCode": "", "color": "",
            "brandSupplier": "", "saleUrl": "", "shareUsageStats": False,
            "deviceCode": device, "paraSettings": [], "delParas": [], **changes,
        })

    def update(self, material_id, *, name=None, thickness=None, remark=None, device="MD2"):
        changes = _changes(name, thickness, remark)
        if not changes:
            raise ValueError("Specify a name, thickness or remark to update")
        current = self._owned(material_id)
        if name is not None:
            self._unique_name(name, exclude=material_id)
        payload = deepcopy(current)
        payload.update(changes)
        if name is not None and name != current["name"]:
            # xTool regenerates translations when the English name changes.
            payload["nameMulti"] = {"en": name}
        if payload == current:
            return current
        payload.update(materialId=material_id, channel="user", deviceCode=device, delParas=[])
        if self.show(material_id) != current:
            raise ValueError("Material changed while preparing the update. Read it again before saving")
        return self._save(payload)

    def delete(self, material_id):
        current = self._owned(material_id)
        if self.show(material_id) != current:
            raise ValueError("Material changed while preparing deletion. Read it again before deleting")
        try:
            # The management UI deletes list IDs, not detail.recordId.
            self.api("/v1/studio/u-material/batch-delete", method="POST", data={"ids": [material_id]})
        except ValueError as error:
            raise ValueError(f"{error}. Deletion may have completed. Inspect list before retrying") from None
        try:
            if any(item["id"] == material_id for item in self.list()):
                raise ValueError("Material is still listed")
        except ValueError as error:
            raise ValueError(f"Deletion of material {material_id} was submitted but could not be verified: {error}") from None
        return {"id": material_id, "deleted": True}

    def update_preset(self, material_id, preset_id, *, power=None, speed=None, device="MD2"):
        """Change an existing preset's power/speed, preserving its native record."""
        _id(material_id)
        _id(preset_id)
        if power is None and speed is None:
            raise ValueError("Specify power or speed to update")
        if power is not None and (type(power) not in (int, float)
                                  or not math.isfinite(power) or not 0 <= power <= 100):
            raise ValueError("Power must be 0–100 percent")
        if speed is not None and (type(speed) not in (int, float)
                                  or not math.isfinite(speed) or speed <= 0):
            raise ValueError("Speed must be positive finite mm/s")
        current = self._owned(material_id)
        payload = deepcopy(current)
        preset = next((p for p in payload["paraSettings"] if p["id"] == preset_id), None)
        if preset is None or preset.get("deviceCode") != device:
            raise ValueError("Cannot find the preset in this material for the requested device")
        if not isinstance(preset.get("rawData"), dict):
            raise ValueError("Preset is missing native rawData")
        if power is not None:
            preset["rawData"]["power"] = power
            # Material detail mirrors rawData here, unlike the process-plan endpoint.
            if "power" in preset:
                preset["power"] = power
        if speed is not None:
            preset["rawData"]["speed"] = speed
            if "speed" in preset:
                preset["speed"] = speed
        if payload == current:
            return current
        payload.update(materialId=material_id, channel="user", deviceCode=device, delParas=[])
        if self.show(material_id) != current:
            raise ValueError("Material changed while preparing the preset update. Read it again before saving")
        return self._save(payload)

    def add_preset(self, material_id, name, *, source_id, power, speed, device="MD2"):
        """Copy an unattached native preset into a material with new power/speed."""
        _id(material_id)
        _id(source_id)
        _changes(name=name)
        if (type(power) not in (int, float) or not math.isfinite(power) or not 0 <= power <= 100
                or type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0):
            raise ValueError("Power must be 0–100 percent and speed must be positive mm/s")
        current = self._owned(material_id)
        if any(p.get("name", "").casefold() == name.casefold() for p in current["paraSettings"]):
            raise ValueError("A preset with this name already exists in the material")
        sources = [p for p in self.presets(0, device=device) if p.get("id") == source_id]
        if len(sources) != 1 or not isinstance(sources[0].get("rawData"), dict):
            raise ValueError("Cannot find the source preset in the device's unattached presets")
        source = sources[0]
        record = {"name": name, "source": "editor", "isDefault": False, "effectImage": "",
                  "rawData": {**source["rawData"], "power": power, "speed": speed}}
        for target, key in (("deviceCode", "deviceMode"), ("laserPowerCode", "laserPower"),
                            ("laserSourceCode", "laserSource"), ("processingModeCode", "processingMode"),
                            ("processingTypeCode", "processingType"), ("processHead", "processHead")):
            value = (source.get(key) or {}).get("code")
            if not isinstance(value, str) or not value:
                raise ValueError(f"Source preset is missing {key}.code")
            record[target] = value
        payload = deepcopy(current)
        payload["paraSettings"].append(record)
        payload.update(materialId=material_id, channel="user", deviceCode=device, delParas=[])
        if self.show(material_id) != current:
            raise ValueError("Material changed while preparing the preset. Read it again before saving")
        return self._save(payload)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage Studio cloud materials. JSON output. No laser control.")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="List your cloud materials, optionally filtering names")
    listing.add_argument("query", nargs="?", default="")
    show = sub.add_parser("show", help="Read material metadata and all device presets")
    show.add_argument("id", type=int)
    presets = sub.add_parser("presets", help="Read processing presets (material 0 = unattached saved presets)")
    presets.add_argument("id", type=int, nargs="?", default=0)
    presets.add_argument("--device", default="MD2", help="Native device code (default: MD2, xTool S1)")
    preset = sub.add_parser("add-preset", help="Copy a saved preset into a material with new power and speed")
    preset.add_argument("id", type=int, help="Material ID")
    preset.add_argument("name")
    preset.add_argument("--from-preset", dest="source_id", type=int, required=True, help="Unattached preset ID from presets 0")
    preset.add_argument("--power", type=float, required=True, help="Laser power in percent")
    preset.add_argument("--speed", type=float, required=True, help="Speed in mm/s")
    preset.add_argument("--device", default="MD2")
    preset_update = sub.add_parser("update-preset", help="Change an existing material preset's power or speed")
    preset_update.add_argument("id", type=int, help="Material ID")
    preset_update.add_argument("preset_id", type=int, help="Existing preset ID")
    preset_update.add_argument("--power", type=float, help="Laser power in percent")
    preset_update.add_argument("--speed", type=float, help="Speed in mm/s")
    preset_update.add_argument("--device", default="MD2")
    create = sub.add_parser("create", help="Create a cloud material without processing presets")
    create.add_argument("name")
    update = sub.add_parser("update", help="Save metadata changes, retaining existing presets")
    update.add_argument("id", type=int)
    update.add_argument("--name", help="Set the English display name; xTool regenerates translations")
    for command in (create, update):
        command.add_argument("--thickness", type=float, help="Material thickness in millimeters")
        command.add_argument("--remark", help="Material notes (empty text clears them)")
        command.add_argument("--device", default="MD2", help="Native device context (default: MD2, xTool S1)")
    delete = sub.add_parser("delete", help="Delete a cloud material and its associated presets")
    delete.add_argument("id", type=int, help="Exact numeric ID from list")
    args = parser.parse_args(argv)
    library = Materials()
    try:
        if args.command == "list":
            result = library.list(args.query)
        elif args.command == "show":
            result = library.show(args.id)
        elif args.command == "presets":
            result = library.presets(args.id, device=args.device)
        elif args.command == "add-preset":
            result = library.add_preset(args.id, args.name, source_id=args.source_id,
                                        power=args.power, speed=args.speed, device=args.device)
        elif args.command == "update-preset":
            result = library.update_preset(args.id, args.preset_id, power=args.power,
                                          speed=args.speed, device=args.device)
        elif args.command == "create":
            result = library.create(args.name, thickness=args.thickness, remark=args.remark or "", device=args.device)
        elif args.command == "update":
            result = library.update(args.id, name=args.name, thickness=args.thickness, remark=args.remark, device=args.device)
        else:
            result = library.delete(args.id)
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    except (ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
