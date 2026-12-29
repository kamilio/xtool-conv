"""xTool Studio Cloud Space files, using the signed-in desktop account."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import shutil
import string
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse, urljoin, quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
from zipfile import BadZipFile

import plyvel
import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from xtool_manifest import fetch_manifest, read_manifest


APP_DATA = Path.home() / "Library/Application Support/xTool Studio"
API = "https://xcs-api.xtool.com/xcs-cloud/v1"
STORAGE = "https://api.xtool.com/efficacy/v1/oss/ststoken/xtool-cloud-storage-cdn"


def studio_session():
    # LevelDB requires an exclusive lock. Read a private disposable copy, never
    # open or modify Studio's live database and never persist the token.
    with tempfile.TemporaryDirectory(prefix=".xtool-session-", dir=Path.cwd()) as tmp:
        snapshot = Path(tmp) / "db"
        shutil.copytree(APP_DATA / "Local Storage/leveldb", snapshot,
                        ignore=shutil.ignore_patterns("LOCK"))
        with plyvel.DB(str(snapshot), create_if_missing=False) as db:
            data = dict(db)
    def read(key):
        value = data.get(b"_atomm://renderer\x00\x01" + key.encode())
        if value is None:
            return None
        return value[1:].decode("utf-16-le" if value[0] == 0 else "latin1")
    token = read("utoken")
    if not token:
        raise ValueError("Sign in to xTool Studio first: no desktop session found")
    return token


def _https_origin(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None:
            port = parsed.port
            return parsed.scheme, parsed.hostname, 443 if port is None else port
    except (ValueError, AttributeError, TypeError):
        pass
    raise ValueError("Only credential-free HTTPS cloud URLs are supported")


class CloudRedirectHandler(HTTPRedirectHandler):
    def __init__(self, deadline):
        self.deadline = deadline
        self.redirects = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = _https_origin(newurl)
        if (origin != _https_origin(req.full_url) and any(name.lower() in {
                "utoken", "authorization", "cookie", "proxy-authorization"
        } for name, _ in req.header_items())):
            raise ValueError("Authenticated cloud requests cannot redirect to a different origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("location") or headers.get("uri")
        if location is None:
            return None
        try:
            if self.redirects >= self.max_redirections:
                raise ValueError("Cloud request exceeded its redirect limit")
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            try:
                newurl = urljoin(req.full_url, quote(location, encoding="iso-8859-1", safe=string.punctuation))
            except (ValueError, UnicodeError):
                raise ValueError("Cloud response contains an invalid redirect URL") from None
            redirected = self.redirect_request(req, fp, code, msg, headers, newurl)
        finally:
            # urllib's default handler reads the entire discarded body. Close it
            # directly so a redirect cannot bypass the download byte limit.
            fp.close()
        self.redirects += 1
        return self.parent.open(redirected, timeout=min(15, remaining))

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def request(url, *, method="GET", data=None, headers=None, max_bytes=16 * 1024 * 1024):
    _https_origin(url)
    deadline = time.monotonic() + 60
    opener = build_opener(CloudRedirectHandler(deadline))
    for attempt in range(3):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            with opener.open(Request(url, data=data, headers=headers or {}, method=method), timeout=min(15, remaining)) as response:
                if response.headers.get("Content-Length") is not None:
                    try:
                        size = int(response.headers["Content-Length"])
                    except ValueError:
                        raise ValueError("Cloud response has an invalid Content-Length") from None
                    if size < 0 or size > max_bytes:
                        raise ValueError(f"Cloud response exceeds its {max_bytes}-byte download limit")
                content = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    chunk = response.read1(min(64 * 1024, max_bytes + 1 - len(content)))
                    if not chunk:
                        return bytes(content)
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ValueError(f"Cloud response exceeds its {max_bytes}-byte download limit")
        except HTTPError as error:
            # Do not include response bodies, URLs, or exception text: any can
            # contain signed storage URLs and authorization credentials.
            status = error.code
            error.close()
            message = f"Cloud request failed (HTTP {status})"
            retry = status in (429, 500, 502, 503, 504)
        except (URLError, OSError, HTTPException):
            message = "Cloud request failed (connection interrupted or timed out)"
            retry = True
        if method != "GET" or not retry or attempt == 2 or time.monotonic() >= deadline:
            raise ValueError(message) from None
        time.sleep(0.25 * (2 ** attempt))


def write_cloud_project(entries, destination, snapshot=None):
    """Publish a complete archive only after its optional revision sidecar."""
    from xtool_project import write_project
    destination = Path(destination)
    provenance = destination.with_suffix(destination.suffix + ".cloud.json")
    for path in (destination, provenance):
        if path.exists() or path.is_symlink():
            raise ValueError(f"Output already exists: {path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".xtool-download-", dir=destination.parent) as folder:
        archive = Path(folder) / "project.xs"
        sidecar = Path(folder) / "revision.json"
        write_project(entries, archive)
        if snapshot is not None:
            sidecar_bytes = (json.dumps(snapshot, indent=2) + "\n").encode()
            sidecar.write_bytes(sidecar_bytes)
            os.link(sidecar, provenance)
        try:
            os.link(archive, destination)
        except BaseException:
            if (snapshot is not None and not provenance.is_symlink() and provenance.exists()
                    and provenance.samefile(sidecar) and provenance.read_bytes() == sidecar_bytes):
                provenance.unlink()
            raise


def write_provenance(source, snapshot):
    provenance = Path(source).with_suffix(Path(source).suffix + ".cloud.json")
    with tempfile.TemporaryDirectory(prefix=".xtool-revision-", dir=provenance.parent) as folder:
        staged = Path(folder) / "revision.json"
        staged.write_text(json.dumps(snapshot, indent=2) + "\n")
        os.replace(staged, provenance)


def validate_publication(entries):
    """Require processable artwork and a lossless native load before publishing."""
    from xtool_checks import validate_processing_project
    from xtool_native import check_native_project
    report = validate_processing_project(entries)
    report["native"] = check_native_project(entries)
    return report


class Cloud:
    def __init__(self, token=None):
        self.token = token or studio_session()

    def import_svg(self, source, *, template, name, output, sheet=None, folder=None, device="MD2"):
        """Create, validate and upload an SVG using a cloud project's settings."""
        from xtool_project import read_project
        from xtool_svg import import_svg
        output = Path(output)
        for path in (output, output.with_suffix(output.suffix + ".cloud.json")):
            if path.exists() or path.is_symlink():
                raise ValueError(f"Output already exists: {path}")
        project = self.resolve(template)
        folder_id = self.folder(folder) if folder else None
        with tempfile.TemporaryDirectory(prefix=".xtool-svg-", dir=Path.cwd()) as temporary:
            downloaded = Path(temporary) / "source.xs"
            self.download(project["cloudProjectId"], downloaded)
            entries = import_svg(read_project(downloaded), source, name=name, sheet=sheet, device=device)
        validate_publication(entries)
        write_cloud_project(entries, output, None)
        try:
            result = self.upload(output, name=name, folder_id=folder_id)
        except Exception as error:
            message = str(error) if isinstance(error, (ValueError, OSError)) else type(error).__name__
            raise ValueError(f"{message}. Prepared project retained at: {output.resolve()}") from None
        return {**result, "file": str(output.resolve())}

    def api(self, path, *, method="GET", data=None, params=None):
        url = API + path
        if params:
            url += "?" + urlencode(params, doseq=True)
        body = None if data is None else json.dumps(data).encode()
        try:
            result = json.loads(request(url, method=method, data=body, headers={
                "uToken": self.token, "Content-Type": "application/json", "Lang": "en",
            }))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("xTool API returned invalid JSON") from None
        if not isinstance(result, dict) or type(result.get("code")) is not int:
            raise ValueError("xTool API returned an invalid response")
        if result.get("code") != 0:
            raise ValueError(f"xTool API error {result['code']}")
        if "data" not in result:
            raise ValueError("xTool API response is missing data")
        return result["data"]

    def find(self, name="", folder_id=None):
        items, current = [], 1
        while True:
            params = {"query": name, "current": current, "pageSize": 100}
            if folder_id:
                params["folderId"] = folder_id
            page = self.api("/front/project/dfandcloud/v3", params=params)
            batch = page.get("list", [])
            items.extend(batch)
            if (not batch or page.get("isLastPage") or
                    ("totalCount" in page and len(items) >= page["totalCount"]) or
                    ("totalCount" not in page and "isLastPage" not in page and len(batch) < 100)):
                return items
            current += 1

    def resolve(self, name):
        if re.fullmatch(r"[0-9a-f]{24}", name):
            detail = self.detail(name)
            if not isinstance(detail, dict) or detail.get("_id") != name:
                raise ValueError("Cloud project detail does not match the requested ID")
            project = {**detail, "cloudProjectId": name}
        else:
            # Cloud search matches the stored title, which usually omits .xs.
            query = name[:-3] if name.casefold().endswith(".xs") else name
            matches = [p for p in self.find(query) if p.get("name", "").casefold().removesuffix(".xs")
                       == name.casefold().removesuffix(".xs")]
            if len(matches) != 1:
                raise ValueError(f"Expected one exact project named {name!r}, found {len(matches)}. Use find to inspect names, then select an exact cloud project ID")
            project = matches[0]
        if project.get("contentType") != "new_cloudv2":
            raise ValueError("This project uses the older cloud format. Open/save it in current Studio before editing with this tool")
        return project

    def detail(self, project_id):
        detail = self.api(f"/front/project/{quote(project_id, safe='')}/detail/v2")
        if not isinstance(detail, dict) or detail.get("_id") != project_id:
            raise ValueError("Cloud project detail does not match the requested ID. Use find to confirm the cloud project ID")
        return detail

    def folder(self, name):
        items, current = [], 1
        while True:
            page = self.api("/front/folder/list", method="POST", data={
                "query": name, "recursive": True, "current": current, "pageSize": 100,
            })
            items.extend(page.get("list", []))
            if page.get("isLastPage") or not page.get("list"):
                break
            current += 1
        matches = [p for p in items if p["name"].casefold() == name.casefold()]
        if len(matches) != 1:
            raise ValueError(f"Expected one exact folder named {name!r}, found {len(matches)}")
        return matches[0]["_id"]

    def download(self, project_id, destination):
        destination = Path(destination)
        for path in (destination, destination.with_suffix(destination.suffix + ".cloud.json")):
            if path.exists() or path.is_symlink():
                raise ValueError(f"Output already exists: {path}")
        detail = self.detail(project_id)
        if not isinstance(detail, dict):
            raise ValueError("Cloud project detail is invalid")
        entries = read_manifest(detail.get("files", []), request)
        if any(detail.get(key) is None for key in ("cloudSyncTime", "revision", "name")):
            raise ValueError("Cloud project detail is missing revision metadata")
        write_cloud_project(entries, destination, {
            "cloudProjectId": project_id, "cloudSyncTime": detail["cloudSyncTime"],
            "revision": detail["revision"], "name": detail["name"],
            **({"localProjectId": detail["id"]} if isinstance(detail.get("id"), str) and detail["id"] else {}),
        })
        return detail

    def inspect(self, name, *, canvas=None):
        """Inspect saved cloud geometry, not live machine-job placement."""
        from xtool_project import read_project
        from xtool_project_cli import inspect_project, select

        project_id = self.resolve(name)["cloudProjectId"]
        with tempfile.TemporaryDirectory(prefix=".xtool-inspect-", dir=Path.cwd()) as temporary:
            source = Path(temporary) / "source.xs"
            detail = self.download(project_id, source)
            report = inspect_project(read_project(source))
        if canvas is not None:
            canvas_id = select(report["canvases"], canvas, "canvas", "title")
            report["canvases"] = [item for item in report["canvases"] if item["id"] == canvas_id]
            report["selected_canvas_id"] = canvas_id
        return {"cloudProjectId": project_id, "name": detail["name"],
                "revision": detail["revision"], "cloudSyncTime": detail["cloudSyncTime"],
                "check": "structure only", "placement": "saved cloud geometry, not live machine-job placement",
                **report}

    def upload(self, source, *, name=None, project_id=None, expected_sync=None, expected_revision=None, folder_id=None):
        from xtool_manifest import MAX_FILES, MAX_FILE_BYTES, MAX_PROJECT_BYTES
        from xtool_project import read_project
        entries = read_project(source)
        sizes = {path: len(content) for path, content in entries.items() if path != ".format"}
        if len(sizes) > MAX_FILES:
            raise ValueError(f"Cloud manifest exceeds {MAX_FILES} files")
        for path, size in sizes.items():
            if size > MAX_FILE_BYTES:
                raise ValueError(f"Cloud file exceeds {MAX_FILE_BYTES} bytes: {path}")
        if sum(sizes.values()) > MAX_PROJECT_BYTES:
            raise ValueError(f"Cloud project exceeds {MAX_PROJECT_BYTES} bytes")
        validate_publication(entries)
        provenance = Path(source).with_suffix(Path(source).suffix + ".cloud.json")
        if not project_id and (provenance.exists() or provenance.is_symlink()):
            raise ValueError(f"Creation requires a separate prepared file without existing cloud provenance: {provenance}. Use --replace with its cloud project ID, or recover after an uncertain save")
        if project_id and (expected_sync is None or type(expected_revision) is not int or expected_revision < 1):
            raise ValueError("Replacement requires expected_sync and expected_revision from the downloaded revision")
        if project_id and (provenance.exists() or provenance.is_symlink()):
            snapshot = json.loads(provenance.read_text())
            if not isinstance(snapshot, dict) or snapshot.get("cloudProjectId") != project_id:
                raise ValueError("Downloaded file belongs to a different cloud project")
            if snapshot.get("cloudSyncTime") != expected_sync or snapshot.get("revision") != expected_revision:
                raise ValueError("Replacement revision differs from the downloaded file's cloud provenance")
        project = json.loads(entries["project.json"])
        current = self.detail(project_id) if project_id else None
        if project_id and (not isinstance(current, dict) or not current.get("id") or current.get("cloudSyncTime") is None
                           or type(current.get("revision")) is not int or not isinstance(current.get("name"), str)):
            raise ValueError("Cloud project detail is missing its identity, revision, name or sync timestamp")
        if current and (current["cloudSyncTime"] != expected_sync or current["revision"] != expected_revision):
            raise ValueError("Cloud project changed since download. Download it again before editing")
        name = name or (current["name"] if current else project.get("projectName")) or Path(source).stem
        checksums = {path: "sha256:" + hashlib.sha256(content).hexdigest()
                     for path, content in entries.items() if path != ".format"}
        current_files = current.get("files", []) if current else []
        if not isinstance(current_files, list):
            current_files = []
        previous = {}
        for item in current_files:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                path = item["path"]
                previous[path] = item if path not in previous else None
        if (current and name == current.get("name") and type(current.get("revision")) is int
                and len(current_files) == len(previous) == len(checksums)
                and all((old := previous.get(path)) and old.get("hash") == checksum
                        and type(old.get("size")) is int and old["size"] == len(entries[path])
                        for path, checksum in checksums.items())):
            read_manifest(current_files, request)
            latest = self.detail(project_id)
            if (not isinstance(latest, dict) or any(latest.get(key) != current.get(key)
                    for key in ("_id", "id", "revision", "cloudSyncTime", "name", "files"))):
                raise ValueError("Cloud project changed during verification. Download it again before editing")
            return {"name": name, "cloudProjectId": project_id, "revision": current["revision"],
                    "cloudSyncTime": current["cloudSyncTime"], "uploadedFiles": 0,
                    "reusedFiles": len(current_files), "unchanged": True}
        if not current:
            query = name[:-3] if name.casefold().endswith(".xs") else name
            if any(p.get("name", "").casefold().removesuffix(".xs") == name.casefold().removesuffix(".xs")
                   for p in self.find(query)):
                raise ValueError(f"Project {name!r} already exists. Use --replace to update it explicitly")
        auth = json.loads(request(STORAGE, headers={"uToken": self.token}))
        if auth.get("code") != 0:
            raise ValueError("xTool storage authorization failed")
        credentials = auth["data"]
        config = credentials["ossConfig"]
        if config["ossType"] != 3:
            raise ValueError("This tool currently supports the Cloudflare storage used by this xTool account")
        profile = json.loads(request("https://passport-api.xtool.com/v1/user/basic", headers={"uToken": self.token}))
        if profile.get("code") != 0:
            raise ValueError("xTool account lookup failed")
        uid = profile["data"]["uid"]
        client = boto3.client("s3", endpoint_url=f"https://{config['ossHost']}", region_name="auto",
                              aws_access_key_id=credentials["accessKeyId"],
                              aws_secret_access_key=credentials["accessKeySecret"],
                              aws_session_token=credentials["stsToken"],
                              config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                                            # Only immutable object PUTs retry; cloud
                                            # revision/create/commit requests do not.
                                            retries={"max_attempts": 2},
                                            request_checksum_calculation="when_required"))
        devices = []
        for device_id in project["modules"]["devices"]:
            device = json.loads(entries[f"devices/device-{device_id}.json"])
            ext = device.get("extId") or device.get("deviceCode")
            identifier = ext or device.get("id") or device_id
            devices.append({"extId": ext, "id": identifier, "name": device.get("extName") or device.get("name") or identifier})
        local_id = current["id"] if current else project["projectId"]
        if not project_id:
            reserved = self.api("/front/project/v2", method="POST", data={
                "id": local_id, "url": "", "size": 1, "name": name, "files": [],
                "deviceInfoList": devices, **({"folderIds": [folder_id]} if folder_id else {}),
            })
            project_id = reserved["cloudProjectId"]
        try:
            if current is None:
                receipt = {"cloudProjectId": project_id, "localProjectId": local_id, "name": name,
                           **{key: reserved[key] for key in ("revision", "cloudSyncTime") if key in reserved}}
                with tempfile.TemporaryDirectory(prefix=".xtool-reservation-", dir=provenance.parent) as folder:
                    staged = Path(folder) / "receipt.json"
                    staged.write_text(json.dumps(receipt, indent=2) + "\n")
                    receipt_bytes = staged.read_bytes()
                    os.link(staged, provenance)
            revision = self.api(f"/front/project/{quote(project_id, safe='')}/revision/v2", method="POST", data={"commitType": "manual"})
            sync_time = revision["cloudSyncTime"]
            number = revision["targetRevision"]
            if current and (sync_time != expected_sync or number != expected_revision + 1):
                raise ValueError("Cloud project changed during upload preparation. Download it again")
            def put(entry):
                path, content = entry
                checksum = checksums[path]
                old = previous.get(path)
                if (old and old.get("hash") == checksum and type(old.get("size")) is int and old["size"] == len(content)
                        and type(old.get("revision")) is int and type(current.get("revision")) is int
                        and 0 < old["revision"] <= current["revision"] and isinstance(old.get("objectKey"), str)
                        and re.fullmatch(rf"projects/{re.escape(project_id)}/revisions/{old['revision']}/objects/"
                                         rf"[0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}/{re.escape(path)}", old["objectKey"])):
                    try:
                        _https_origin(old.get("url", ""))
                        url = urlparse(old.get("url", ""))
                        reusable = url.path.endswith("/" + quote(old["objectKey"], safe="/"))
                    except (ValueError, AttributeError, TypeError):
                        reusable = False
                    if reusable:
                        return {key: old[key] for key in ("path", "objectKey", "url", "hash", "size", "revision")}
                key = f"projects/{project_id}/revisions/{number}/objects/{uuid4()}/{path}"
                remote = f"{config['prefixDir']}{uid}/xcs-cloud-storage/{key}"
                content_type = "image/png" if path.endswith(".png") else "application/octet-stream"
                try:
                    client.put_object(Bucket=config["bucket"], Key=remote, Body=content,
                                      ContentType=content_type, IfNoneMatch="*")
                except (ClientError, BotoCoreError) as error:
                    raise ValueError(f"Storage upload failed for {path} ({type(error).__name__})") from None
                return {"path": path, "objectKey": key,
                        "url": f"https://{credentials['host']}/{quote(remote, safe='/')}",
                        "hash": checksum,
                        "size": len(content), "revision": number}
            with ThreadPoolExecutor(max_workers=8) as pool:
                files = list(pool.map(put, ((p, b) for p, b in entries.items() if p != ".format")))
            if current:
                latest = self.detail(project_id)
                if (not isinstance(latest, dict) or any(latest.get(key) != current.get(key)
                        for key in ("_id", "id", "revision", "cloudSyncTime", "name", "files"))):
                    raise ValueError("Cloud project changed while uploading objects. Download it again before editing")
            by_path = {f["path"]: f for f in files}
            cover = by_path.get(project.get("cover"), {}).get("url")
            self.api(f"/front/project/{quote(project_id, safe='')}/v2", method="PUT", data={
                "id": local_id, "url": by_path["project.json"]["objectKey"],
                "size": sum(f["size"] for f in files), "cloudSyncTime": sync_time,
                "name": name, "deviceInfoList": devices, "files": files,
                "commitType": "manual", "revision": number,
                **({"coverImage": cover} if cover else {}),
            })
            saved = self.detail(project_id)
            if saved.get("revision") != number or saved.get("name") != name or saved.get("cloudSyncTime") is None:
                raise ValueError("Cloud save verification returned a different revision or name, or no sync timestamp")
            if {f["path"]: (f["hash"], f["size"]) for f in saved["files"]} != {f["path"]: (f["hash"], f["size"]) for f in files}:
                raise ValueError("Cloud save completed but verification differs from the uploaded files")
            read_manifest(saved["files"], request)
            reused = sum(item["objectKey"] == (previous.get(item["path"]) or {}).get("objectKey") for item in files)
            result = {"name": saved["name"], "cloudProjectId": project_id, "revision": saved["revision"],
                      "cloudSyncTime": saved["cloudSyncTime"], "uploadedFiles": len(files) - reused, "reusedFiles": reused}
            if current is None:
                if provenance.read_bytes() != receipt_bytes or read_project(source) != entries:
                    raise ValueError("Prepared project or creation receipt changed during upload")
                result["localProjectId"] = local_id
                write_provenance(source, result)
            return result
        except (ValueError, OSError, KeyError, TypeError) as error:
            message = str(error) if isinstance(error, ValueError) else type(error).__name__
            raise ValueError(f"Project {project_id}: {message}. Check this project before retrying; the save may have completed") from None

    def recover(self, source):
        """Verify an already committed save; never reserve, upload or commit."""
        from xtool_project import read_project
        entries = read_project(source)
        validate_publication(entries)
        provenance = Path(source).with_suffix(Path(source).suffix + ".cloud.json")
        if not provenance.is_file() or provenance.is_symlink():
            raise ValueError("Recovery requires cloud provenance beside the exact prepared .xs file")
        receipt_bytes = provenance.read_bytes()
        receipt = json.loads(receipt_bytes)
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("cloudProjectId"), str)
                or not receipt["cloudProjectId"] or ("localProjectId" in receipt and
                    (not isinstance(receipt["localProjectId"], str) or not receipt["localProjectId"]))
                or not isinstance(receipt.get("name"), str)):
            raise ValueError("Cloud provenance does not identify this prepared project")
        project_id = receipt["cloudProjectId"]
        detail = self.detail(project_id)
        if (not isinstance(detail, dict) or detail.get("_id") != project_id
                or ("localProjectId" in receipt and detail.get("id") != receipt["localProjectId"])
                or not isinstance(detail.get("name"), str) or not detail["name"]):
            raise ValueError("Cloud project identity differs from provenance or its name is missing")
        if type(detail.get("revision")) is not int or detail["revision"] < 1 or not detail.get("files") or detail.get("cloudSyncTime") is None:
            raise ValueError("Recovery cannot confirm a committed project; empty reservations are not resumed")
        saved_entries = read_manifest(detail["files"], request)
        # Upload excludes the local marker; read_manifest validates and restores it.
        if ({path: content for path, content in saved_entries.items() if path != ".format"}
                != {path: content for path, content in entries.items() if path != ".format"}):
            raise ValueError("Committed cloud files differ from the prepared project; recovery made no cloud changes")
        latest = self.detail(project_id)
        if (not isinstance(latest, dict) or any(latest.get(key) != detail.get(key)
                for key in ("_id", "id", "name", "revision", "cloudSyncTime", "files"))):
            raise ValueError("Cloud project changed during recovery verification")
        if provenance.read_bytes() != receipt_bytes or read_project(source) != entries:
            raise ValueError("Prepared project or creation receipt changed during recovery verification")
        result = {"name": detail["name"], "cloudProjectId": project_id,
                  **({"localProjectId": detail["id"]} if isinstance(detail.get("id"), str) and detail["id"] else {}),
                  "revision": detail["revision"], "cloudSyncTime": detail["cloudSyncTime"],
                  "uploadedFiles": 0, "reusedFiles": len(detail["files"]), "unchanged": True}
        write_provenance(source, result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    find = commands.add_parser("find", help="Find cloud projects by partial name")
    find.add_argument("name", nargs="?", default="")
    inspect = commands.add_parser("inspect", help="Inspect saved cloud geometry and processing settings",
                                  description="Inspect saved cloud geometry, not live machine-job placement")
    inspect.add_argument("name", help="Exact project name or cloud ID")
    inspect.add_argument("--canvas", help="Exact canvas title or ID (default: all canvases)")
    download = commands.add_parser("download", help="Download a project by exact name or cloud ID to .xs")
    download.add_argument("name", help="Exact project name or cloud ID")
    download.add_argument("-o", "--output", required=True, type=Path)
    for command, help_text in (("repair", "Repair metadata and save the cloud project"),
                               ("defaults", "Apply saved defaults and save the cloud project")):
        repair = commands.add_parser(command, help=help_text, description=help_text)
        repair.add_argument("name", help="Exact project name or cloud ID")
        repair.add_argument("-o", "--output", required=True, type=Path)
    upload = commands.add_parser("upload", help="Upload a new local project, or use --replace for a downloaded project")
    upload.add_argument("file", type=Path)
    upload.add_argument("--name")
    upload.add_argument("--folder")
    upload.add_argument("--replace", metavar="NAME_OR_ID", help="Replace the project selected by exact name or cloud ID")
    svg = commands.add_parser("import-svg", help="Import a laser SVG and save a new cloud project")
    svg.add_argument("file", type=Path)
    svg.add_argument("--from", dest="template", required=True, help="Cloud project name or ID supplying processing settings")
    svg.add_argument("--name", required=True)
    svg.add_argument("--sheet", type=float, nargs=2, metavar=("WIDTH_MM", "HEIGHT_MM"))
    svg.add_argument("--device", default="MD2", help="Native device code (default: MD2, xTool S1)")
    svg.add_argument("--folder")
    svg.add_argument("-o", "--output", type=Path, required=True)
    recover = commands.add_parser("recover", help="Verify a committed save using cloud reads only",
                                  description="Verify a committed save using cloud reads only")
    recover.add_argument("file", type=Path)
    create = commands.add_parser("create", help="Create a new cloud project from an existing cloud project")
    create.add_argument("name")
    create.add_argument("--from", dest="template", required=True, metavar="NAME_OR_ID", help="Source project's exact name or cloud ID")
    create.add_argument("--folder")
    for command in ("edit", "edit-file"):
        edit = commands.add_parser(command, help="Edit cuff names in a cloud project" if command == "edit" else "Edit names in a local .xs file")
        edit.add_argument("name", help="Exact project name or cloud ID" if command == "edit" else "Local .xs file")
        edit.add_argument("--canvas", help="Exact canvas title or ID from inspect (default: all canvases)")
    for edit in (create, commands.choices["edit"], commands.choices["edit-file"]):
        edit.add_argument("--text", required=edit is not create)
        edit.add_argument("--match", help="Exact native text object ID or existing text to edit instead of marked cuff names")
        edit.add_argument("--font-file", type=Path)
        edit.add_argument("--max-width", type=float, default=26, help="Maximum name width in millimeters (default: 26)")
        edit.add_argument("-o", "--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        from xtool_project import read_project, clone_project, write_project, edit_names, DEFAULT_FONT
        if hasattr(args, "output"):
            for path in (args.output, args.output.with_suffix(args.output.suffix + ".cloud.json")):
                if path.exists() or path.is_symlink():
                    raise ValueError(f"Output already exists: {path}")
        if hasattr(args, "max_width") and (not math.isfinite(args.max_width) or args.max_width <= 0):
            raise ValueError("--max-width must be finite and positive")
        def edit(entries):
            canvas_id = None
            if getattr(args, "canvas", None) is not None:
                from xtool_project_cli import inspect_project, select
                canvas_id = select(inspect_project(entries)["canvases"], args.canvas, "canvas", "title")
            return edit_names(entries, args.text, match=args.match, font_file=args.font_file or DEFAULT_FONT,
                              max_width=args.max_width, canvas_id=canvas_id)[0] if args.text is not None else entries
        if args.command == "edit-file":
            provenance = Path(args.name).with_suffix(Path(args.name).suffix + ".cloud.json")
            snapshot = json.loads(provenance.read_text()) if provenance.exists() else None
            if provenance.exists() and not isinstance(snapshot, dict):
                raise ValueError("Cloud revision sidecar must contain a JSON object")
            entries = edit(read_project(args.name))
            validate_publication(entries)
            write_cloud_project(entries, args.output, snapshot)
            print(json.dumps({"file": str(args.output.resolve())}))
            return
        if args.command == "upload" and not args.replace:
            provenance = args.file.with_suffix(args.file.suffix + ".cloud.json")
            if provenance.exists() or provenance.is_symlink():
                raise ValueError(f"Creation requires a separate prepared file without existing cloud provenance: {provenance}. Use --replace with its cloud project ID, or recover after an uncertain save")
        cloud = Cloud()
        if args.command == "import-svg":
            print(json.dumps(cloud.import_svg(args.file, template=args.template, name=args.name,
                                             output=args.output, sheet=args.sheet, folder=args.folder, device=args.device)))
        elif args.command == "find":
            for item in cloud.find(args.name):
                print(json.dumps({key: item.get(key) for key in ("name", "cloudProjectId", "contentType", "size")}, ensure_ascii=False))
        elif args.command == "inspect":
            print(json.dumps(cloud.inspect(args.name, canvas=args.canvas), ensure_ascii=False))
        elif args.command == "download":
            project = cloud.resolve(args.name)
            detail = cloud.download(project["cloudProjectId"], args.output)
            print(json.dumps({"file": str(args.output.resolve()), "revision": detail.get("revision")}))
        elif args.command == "recover":
            result = cloud.recover(args.file)
            print(json.dumps({**result, "file": str(args.file.resolve())}))
        elif args.command in ("repair", "defaults"):
            from xtool_repair import repair_project
            project = cloud.resolve(args.name)
            project_id = project["cloudProjectId"]
            detail = cloud.detail(project_id)
            if not isinstance(detail, dict) or any(detail.get(key) is None for key in ("cloudSyncTime", "revision", "name")):
                raise ValueError("Cloud project detail is missing revision metadata")
            entries, changes = repair_project(fetch_manifest(detail.get("files", []), request))
            if args.command == "defaults":
                from xtool_presets import apply_defaults
                entries = apply_defaults(entries)
            report = validate_publication(entries)
            write_cloud_project(entries, args.output, {
                "cloudProjectId": project_id, "cloudSyncTime": detail["cloudSyncTime"],
                "revision": detail["revision"], "name": detail["name"],
            })
            provenance = args.output.with_suffix(args.output.suffix + ".cloud.json")
            prepared = ((args.output, args.output.read_bytes()), (provenance, provenance.read_bytes()))
            result = cloud.upload(args.output, project_id=project_id, expected_sync=detail["cloudSyncTime"],
                                  expected_revision=detail["revision"])
            if any(not path.is_file() or path.read_bytes() != content for path, content in prepared):
                raise ValueError(f"Project {result['cloudProjectId']}: cloud save completed at revision {result['revision']}, but the local project or provenance changed; local provenance was not refreshed")
            write_provenance(args.output, result)
            print(json.dumps({**result, "file": str(args.output.resolve()), "changes": changes, **report}))
        elif args.command == "upload":
            if args.replace and args.folder:
                raise ValueError("--folder is for new projects. Replacements keep their existing folder")
            folder_id = cloud.folder(args.folder) if args.folder else None
            if args.replace:
                project = cloud.resolve(args.replace)
                provenance = args.file.with_suffix(args.file.suffix + ".cloud.json")
                if not provenance.exists():
                    raise ValueError(f"Replacement requires the download revision sidecar: {provenance}. Download the current project and keep its .cloud.json file beside the edited .xs")
                receipt_bytes = provenance.read_bytes()
                snapshot = json.loads(receipt_bytes)
                if (not isinstance(snapshot, dict) or snapshot.get("cloudSyncTime") is None
                        or type(snapshot.get("revision")) is not int or snapshot["revision"] < 1):
                    raise ValueError("Replacement sidecar is missing cloudSyncTime or revision. Download the current project again and keep its .cloud.json file beside the edited .xs")
                if snapshot.get("cloudProjectId") != project["cloudProjectId"]:
                    raise ValueError("Downloaded file belongs to a different cloud project")
                prepared = ((args.file, args.file.read_bytes()), (provenance, receipt_bytes))
                result = cloud.upload(args.file, name=args.name, project_id=project["cloudProjectId"],
                                      expected_sync=snapshot["cloudSyncTime"], expected_revision=snapshot["revision"])
                if any(not path.is_file() or path.read_bytes() != content for path, content in prepared):
                    raise ValueError(f"Project {result['cloudProjectId']}: cloud save completed at revision {result['revision']}, but the local project or provenance changed; local provenance was not refreshed")
                write_provenance(args.file, result)
            else:
                name = args.name or args.file.stem
                entries = clone_project(read_project(args.file), name)
                folder = Path(tempfile.mkdtemp(prefix="xtool-create-", dir=Path.cwd()))
                copy = folder / "project.xs"
                try:
                    write_project(entries, copy)
                except BaseException:
                    shutil.rmtree(folder)
                    raise
                try:
                    result = cloud.upload(copy, name=name, folder_id=folder_id)
                except Exception as error:
                    message = str(error) if isinstance(error, (ValueError, OSError)) else type(error).__name__
                    raise ValueError(f"{message}. Prepared project retained at: {copy.resolve()}") from None
                shutil.rmtree(folder)
            print(json.dumps(result))
        else:
            template_name = args.template if args.command == "create" else args.name
            project = cloud.resolve(template_name)
            folder_id = cloud.folder(args.folder) if args.command == "create" and args.folder else None
            with tempfile.TemporaryDirectory(prefix=".xtool-edit-", dir=Path.cwd()) as tmp:
                source = Path(tmp) / "project.xs"
                detail = cloud.download(project["cloudProjectId"], source)
                entries = read_project(source)
                if args.command == "create":
                    entries = clone_project(entries, args.name)
                snapshot = json.loads(source.with_suffix(".xs.cloud.json").read_text()) if args.command == "edit" else None
                entries = edit(entries)
                validate_publication(entries)
                write_cloud_project(entries, args.output, snapshot)
                if args.command == "edit":
                    provenance = args.output.with_suffix(args.output.suffix + ".cloud.json")
                    prepared = ((args.output, args.output.read_bytes()), (provenance, provenance.read_bytes()))
                result = cloud.upload(args.output, name=args.name if args.command == "create" else None, folder_id=folder_id,
                                      project_id=project["cloudProjectId"] if args.command == "edit" else None,
                                      expected_sync=detail["cloudSyncTime"] if args.command == "edit" else None,
                                      expected_revision=detail["revision"] if args.command == "edit" else None)
                if args.command == "edit":
                    if any(not path.is_file() or path.read_bytes() != content for path, content in prepared):
                        raise ValueError(f"Project {result['cloudProjectId']}: cloud save completed at revision {result['revision']}, but the local project or provenance changed; local provenance was not refreshed")
                    write_provenance(args.output, result)
                print(json.dumps({**result, "file": str(args.output.resolve())}))
    except (ValueError, OSError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
