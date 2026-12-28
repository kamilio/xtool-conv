"""Read a cloud revision's objects and validate its native Studio structure."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import PurePosixPath
import re
from urllib.parse import urlparse

from xtool_project import validate_project


MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_PROJECT_BYTES = 512 * 1024 * 1024
MAX_FILES = 10_000


def fetch_manifest(files, fetch):
    """Fetch byte-verified entries, without accepting their native structure."""
    if not isinstance(files, list) or not files:
        raise ValueError("Project has no v2 file manifest")
    if len(files) > MAX_FILES:
        raise ValueError(f"Cloud manifest exceeds {MAX_FILES} files")
    paths = set()
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Invalid cloud manifest file entry")
        path = item.get("path")
        if (not isinstance(path, str) or not path or "\\" in path
                or any(ord(char) < 32 for char in path)
                or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
                or str(PurePosixPath(path)) != path or path == "."):
            raise ValueError(f"Invalid cloud archive path: {path!r}")
        if path in paths:
            raise ValueError(f"Duplicate cloud archive path: {path}")
        paths.add(path)
        if not isinstance(item.get("hash"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", item["hash"]):
            raise ValueError(f"Cloud file is missing a SHA-256 checksum: {path}")
        if type(item.get("size")) is not int or item["size"] < 0:
            raise ValueError(f"Cloud file is missing a valid byte length: {path}")
        if item["size"] > MAX_FILE_BYTES:
            raise ValueError(f"Cloud file exceeds {MAX_FILE_BYTES} bytes: {path}")
        total += item["size"]
        if total > MAX_PROJECT_BYTES:
            raise ValueError(f"Cloud project exceeds {MAX_PROJECT_BYTES} bytes")
        try:
            url = urlparse(item.get("url", ""))
            valid_url = (url.scheme == "https" and url.hostname
                         and url.username is None and url.password is None
                         and (url.port is None or 0 <= url.port <= 65535))
        except (ValueError, AttributeError, TypeError):
            valid_url = False
        if not valid_url:
            raise ValueError(f"Cloud file is missing a valid HTTPS URL: {path}")

    def read(item):
        content = fetch(item["url"], max_bytes=item["size"])
        path = item["path"]
        if "sha256:" + hashlib.sha256(content).hexdigest() != item["hash"]:
            raise ValueError(f"Cloud file checksum mismatch: {path}")
        if len(content) != item["size"]:
            raise ValueError(f"Cloud file length mismatch: {path}")
        return path, content

    with ThreadPoolExecutor(max_workers=8) as pool:
        entries = dict(pool.map(read, files))
    if ".format" in entries and entries[".format"] != b"v2":
        raise ValueError("Cloud project has an unsupported .format marker")
    entries[".format"] = b"v2"
    return entries


def read_manifest(files, fetch):
    """Fetch and validate native entries using fetch(url, max_bytes=size)."""
    entries = fetch_manifest(files, fetch)
    validate_project(entries)
    return entries
