"""Apply the owner's saved S1 processing presets without selecting a material."""

import json
import math
from uuid import NAMESPACE_URL, uuid5

from xtool_cloud import request, studio_session
from xtool_project import encode, validate_project
from xtool_repair import repair_project


PRESET_NAMES = {
    "VECTOR_CUTTING": "Wood 1/4 Cut Default",
    "VECTOR_ENGRAVING": "Wood Score Default",
    "BITMAP_ENGRAVING": "Wood Engrave Default",
}
PRESET_URL = "https://xcs-api.xtool.com/easy-set/v2/studio/get/material/process-plan"


def _validate_defaults(defaults):
    if not isinstance(defaults, dict) or set(defaults) != set(PRESET_NAMES):
        raise ValueError("Saved defaults must contain cut, score and bitmap engraving presets")
    for operation, name in PRESET_NAMES.items():
        preset = defaults[operation]
        if not isinstance(preset, dict) or preset.get("name") != name:
            raise ValueError(f"Expected saved preset {name!r} for {operation}")
        values = preset.get("rawData")
        if type(preset.get("id")) is not int or preset["id"] <= 0 or not isinstance(values, dict):
            raise ValueError(f"Saved preset {name!r} is missing its ID or rawData")
        for key in ("power", "speed", "repeat", *(("density",) if operation == "BITMAP_ENGRAVING" else ())):
            value = values.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"Saved preset {name!r} has invalid {key}: {value!r}")
        if values["power"] > 100 or int(values["repeat"]) != values["repeat"]:
            raise ValueError(f"Saved preset {name!r} has invalid power or repeat")
        if values.get("processingLightSource") != "blue":
            raise ValueError(f"Saved preset {name!r} does not use the blue laser")
        if set(values).intersection({"processingType", "material", "materialId", "materialType", "thickness"}):
            raise ValueError(f"Saved preset {name!r} contains operation or material fields")


def load_defaults():
    """Read exact saved presets from the signed-in account, never inferred values."""
    response = json.loads(request(PRESET_URL, method="POST", data=encode({
        "channel": "xtool", "materialId": 0, "device": "MD2",
    }), headers={"uToken": studio_session(), "Content-Type": "application/json"}))
    if (not isinstance(response, dict) or response.get("code") != 0
            or not isinstance(response.get("data"), list)
            or any(not isinstance(p, dict) for p in response["data"])):
        raise ValueError("Could not load saved xTool processing presets")
    result = {}
    for operation, name in PRESET_NAMES.items():
        matches = [p for p in response["data"] if p.get("name") == name
                   and p.get("deviceMode", {}).get("code") == "MD2"
                   and p.get("laserPower", {}).get("code") == "40"
                   and p.get("laserSource", {}).get("code") == "blue"
                   and p.get("processingMode", {}).get("code") == "LASER_PLANE"
                   and p.get("processingType", {}).get("code") == operation]
        if len(matches) != 1:
            raise ValueError(f"Expected one saved S1 40W preset {name!r}, found {len(matches)}")
        result[operation] = matches[0]
    _validate_defaults(result)
    return result


def apply_defaults(entries, defaults=None):
    """Return native entries using saved cut, score and engraving parameters.

    Filled vectors keep their vector processing type and fill settings, using the
    shared engraving parameters from Wood Engrave Default. Canvas material,
    thickness, drawing geometry and base profile values stay intact. Missing old patch
    references are repaired only by the explicitly selected saved defaults.
    """
    project = json.loads(entries["project.json"])
    devices = {device_id: json.loads(entries[f"devices/device-{device_id}.json"])
               for device_id in project["modules"]["devices"]}
    for device in devices.values():
        if device.get("deviceCode") != "MD2" or device.get("power") != [40]:
            raise ValueError("Saved glove defaults require an xTool S1 40W project")
    defaults = load_defaults() if defaults is None else defaults
    _validate_defaults(defaults)
    profiles = json.loads(entries["profiles.json"])["profiles"]
    result = dict(entries)
    for device_id, device in devices.items():
        for canvas_id in project["modules"]["canvases"]:
            canvas = json.loads(entries[f"canvases/{canvas_id}.json"])
            display_ids = {d["id"] for i in canvas["chunkLayout"]["chunkIndexes"]
                           for d in json.loads(entries[f"canvases/{canvas_id}/displays-{i}.json"])["displays"]}
            for mode_name, mode in device["processing"][canvas_id]["modes"].items():
                if mode_name != "LASER_PLANE":
                    raise ValueError("Saved glove defaults require LASER_PLANE processing")
                effective_profiles = {**profiles, **mode.get("profiles", {})}
                replaced_patches = set()
                for binding in mode.get("bindings", []):
                    if binding.get("shadowOf") or not display_ids.intersection(binding.get("displayIds", [])):
                        continue
                    profile = effective_profiles[binding["baseProfileId"]]
                    values = dict(profile.get("values", {}))
                    material = {}
                    patches = mode.get("patches", {})
                    for patch_id in binding.get("patchIds", []):
                        patch = patches.get(patch_id)
                        if patch is None:
                            continue
                        values.update(patch.get("overrides", {}))
                        material.update(patch.get("material") or {})
                    operation = values.get("processingType", profile["processingType"])
                    if operation == profile["processingType"]:
                        values.pop("processingType", None)
                    source_type = "BITMAP_ENGRAVING" if operation == "FILL_VECTOR_ENGRAVING" else operation
                    if source_type not in defaults:
                        raise ValueError(f"No saved glove preset for processing type {operation!r}")
                    preset = defaults[source_type]
                    desired = dict(preset["rawData"])
                    if operation == "FILL_VECTOR_ENGRAVING":
                        desired.pop("bitmapMode", None)
                    material.update(materialType="customize", paramSource="savedScheme", paramSchemeId=preset["id"])
                    for key in ("materialType", "paramSource", "paramSchemeId"):
                        values.pop(key, None)
                    values.update(desired)
                    # One full native patch keeps previous per-object fill options,
                    # while making old power/speed overrides unable to win later.
                    patch = {"profileId": binding["baseProfileId"], "source": "material",
                             "material": material, "overrides": values}
                    previous = patches.get(binding.get("patchIds", [None])[-1]) if binding.get("patchIds") else None
                    if previous and {k: v for k, v in previous.items() if k != "id"} == patch:
                        replaced_patches.update(binding["patchIds"][:-1])
                        binding["patchIds"] = binding["patchIds"][-1:]
                        continue
                    patch_id = "patch:" + str(uuid5(NAMESPACE_URL,
                        f"xtool-defaults:{device_id}:{canvas_id}:{mode_name}:{binding['bindingId']}"))
                    patch["id"] = patch_id
                    mode.setdefault("patches", {})[patch_id] = patch
                    replaced_patches.update(binding.get("patchIds", []))
                    binding["patchIds"] = [patch_id]
                referenced_patches = {identity for binding in mode.get("bindings", [])
                                      for identity in binding.get("patchIds", [])}
                for identity in replaced_patches - referenced_patches:
                    mode["patches"].pop(identity, None)
        result[f"devices/device-{device_id}.json"] = encode(device)
    # Studio deduplicates patches by base profile and values across canvases.
    # Independent profile IDs prevent a later edit from deleting another canvas's patch.
    result, _ = repair_project(result)
    validate_project(result)
    return result
