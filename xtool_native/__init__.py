"""Check .xs serialization with the installed Studio parser, without running Studio.

This checks native loading, geometry hydration, snapshot serialization, and
parameter-edit isolation in memory. It does not initialize the editor renderer,
fonts, device extensions, or a laser.
"""

from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED


STUDIO_ASAR = Path("/Applications/xTool Studio.app/Contents/Resources/app.asar")


def check_native_project(source, *, production=True):
    """Return native canvas counts, or raise ValueError on loss/incompatibility.

    source is a local .xs path or the existing {archive_path: bytes} mapping.
    The source is never written. Durable display customData.xtoolConv.flipJig
    records must survive loading and serialization, with only native six-decimal
    numeric normalization allowed. Production mode additionally rejects empty
    canvases, unverified display types, missing PATH/TEXT/BITMAP geometry, and
    empty CIRCLE dimensions in the native model, and
    probes native parameter edits for cross-canvas corruption, including paired
    edits/restoration with active-mode export/reload. Processing-type switches
    and profile replacement are not covered. Run the separate
    processing validator too; this does not prove a project is safe to process.
    """
    node = shutil.which("node")
    if node is None:
        raise ValueError("Native Studio check requires Node.js 22 or newer")
    if not STUDIO_ASAR.is_file():
        raise ValueError(f"Native Studio runtime is not installed: {STUDIO_ASAR}")
    if isinstance(source, dict):
        data = BytesIO()
        with ZipFile(data, "w", ZIP_DEFLATED) as archive:
            for name, content in source.items():
                archive.writestr(name, content)
        payload = data.getvalue()
    else:
        payload = Path(source).read_bytes()
    try:
        result = subprocess.run(
            [node, "--experimental-vm-modules", str(Path(__file__).with_name("bridge.mjs")),
             str(STUDIO_ASAR), "production" if production else "structure"],
            input=payload, capture_output=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Native Studio check exceeded 60 seconds") from None
    try:
        report = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Native Studio check could not run; Node.js 22 or newer is required") from None
    if result.returncode:
        raise ValueError(report["error"])
    return report
