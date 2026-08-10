# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""Deploy a directory to Cloudflare Pages from pure Python.

No Node. No wrangler. No third-party packages — standard library only.

This is the reusable core extracted from a working autonomous deployment
pipeline. It implements Cloudflare's four-stage Direct Upload exactly as
wrangler does it, including the three details that fail *silently* if you
get them wrong:

  1. The asset key is  blake3(base64(contents) + extension).hex()[:32]
     Not SHA-256, not a hash of the raw bytes. A wrong key is accepted by
     the API without complaint and the asset is then never served.
  2. Stages 2 and 3 take NO /accounts/<id> path prefix — the JWT from
     stage 1 already carries the account scope.
  3. If you ship Pages Functions, the _worker.bundle part must carry the
     INNER multipart's Content-Type, boundary included.

Usage
-----
    import cf_pages

    result = cf_pages.deploy(
        directory   = "./public",
        account_id  = os.environ["CLOUDFLARE_ACCOUNT_ID"],
        project     = "my-site",
        token       = os.environ["CLOUDFLARE_API_TOKEN"],
    )
    print(result["url"])

With Pages Functions (Advanced Mode), pass the ES modules. The first entry
is the entry point and must be named "_worker.js":

    result = cf_pages.deploy(
        directory = "./public",
        ...,
        worker_modules = [
            ("_worker.js", open("worker/_worker.js").read()),
            ("api.js",     open("worker/api.js").read()),
        ],
        redirects = "/old  /new  301\\n",
    )

Requirements
------------
blake3.py from this bundle must be importable.

An API token with Pages edit permission: dash.cloudflare.com -> My Profile
-> API Tokens -> Create Token -> template "Edit Cloudflare Workers".
The account id is in the dashboard URL.

Part of "The ORIX Code".
"""
from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import time
import urllib.request
import urllib.error
import uuid

import blake3 as _b3

API_HOST = "https://api.cloudflare.com"
API_PREFIX = "/client/v4"

#: Assets per upload request. Wrangler's ceiling is 1000 per bucket.
BATCH_FILES = 500

#: Cloudflare Pages rejects individual assets above this size.
MAX_ASSET_BYTES = 25 * 1024 * 1024

#: Never uploaded as assets. Mirrors wrangler's IGNORE_LIST in
#: packages/wrangler/src/pages/validate.ts — _redirects and _headers travel
#: as their own form fields, _worker.js and functions/ go into the bundle,
#: and the rest is local clutter that would otherwise become public URLs.
IGNORE_NAMES = {
    "_worker.js", "_redirects", "_headers", "_routes.json",
    ".DS_Store", ".wrangler",
}
IGNORE_DIRS = {"functions", "node_modules", ".git", ".wrangler"}


class DeployError(RuntimeError):
    """Any stage failed. The message carries the HTTP status and response."""


# ----------------------------------------------------------------------
#  The hash. This is the whole reason people get stuck.
# ----------------------------------------------------------------------
def asset_key(data: bytes, relative_path: str) -> str:
    """Cloudflare's asset key for one file.

    Equivalent to hashFile() in
    packages/deploy-helpers/src/deploy/helpers/hash.ts:

        blake3hash(base64Contents + extension).toString("hex").slice(0, 32)

    Note what is hashed: the BASE64 TEXT of the contents, with the file
    extension (no leading dot) appended, truncated to 32 hex characters.
    """
    ext = os.path.splitext(relative_path)[1][1:]
    b64 = base64.b64encode(data)                      # ASCII, like JS toString("base64")
    return _b3.blake3_hex(b64 + ext.encode("ascii"))[:32]


# ----------------------------------------------------------------------
#  HTTP
# ----------------------------------------------------------------------
def _request(method: str, url: str, body=None, headers=None, timeout=300):
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw[:1000]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"error": raw[:1000]}
    except Exception as e:                              # network, DNS, timeout
        return 0, {"error": f"{type(e).__name__}: {e}"}


def _multipart(parts, boundary=None):
    """Build multipart/form-data byte-for-byte the way undici does it.

    ("field", name, value)                 -> Content-Disposition, NO Content-Type
    ("file", name, filename, data, ctype)  -> Content-Disposition with filename
                                              plus an explicit Content-Type

    Returns (boundary, body_bytes). The distinction matters: Cloudflare
    rejects a manifest sent as a file part.
    """
    if boundary is None:
        boundary = "----cfpages" + uuid.uuid4().hex
    buf = io.BytesIO()
    for part in parts:
        buf.write(("--" + boundary + "\r\n").encode("latin-1"))
        if part[0] == "field":
            _, name, value = part
            buf.write(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name)
                      .encode("latin-1"))
            buf.write(value.encode("utf-8") if isinstance(value, str) else value)
        else:
            _, name, filename, data, ctype = part
            buf.write(('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                       % (name, filename)).encode("latin-1"))
            buf.write(("Content-Type: " + ctype + "\r\n\r\n").encode("latin-1"))
            buf.write(data.encode("utf-8") if isinstance(data, str) else data)
        buf.write(b"\r\n")
    buf.write(("--" + boundary + "--\r\n").encode("latin-1"))
    return boundary, buf.getvalue()


# ----------------------------------------------------------------------
#  Files
# ----------------------------------------------------------------------
def collect_files(root: str):
    """Walk root, returning [(posix_relative_path, bytes)] minus the ignore list."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS]
        for fn in filenames:
            if fn in IGNORE_NAMES:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            with open(full, "rb") as fh:
                out.append((rel, fh.read()))
    return out


# ----------------------------------------------------------------------
#  The four stages
# ----------------------------------------------------------------------
def ensure_project(account_id, project, token, production_branch="main"):
    """Create the Pages project if it does not exist yet. Idempotent."""
    url = f"{API_HOST}{API_PREFIX}/accounts/{account_id}/pages/projects"
    status, data = _request(
        "POST", url,
        json.dumps({"name": project, "production_branch": production_branch}).encode(),
        {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    if status in (200, 201):
        return True
    if status in (400, 409) and "exist" in str(data).lower():
        return True
    if status in (401, 403):
        raise DeployError(f"auth failed ({status}): token lacks Pages permission "
                          f"or the account id is wrong")
    raise DeployError(f"could not create project ({status}): {str(data)[:300]}")


def get_upload_token(account_id, project, token) -> str:
    """Stage 1: exchange the API token for a short-lived, account-scoped JWT."""
    url = (f"{API_HOST}{API_PREFIX}/accounts/{account_id}"
           f"/pages/projects/{project}/upload-token")
    last = None
    for method in ("POST", "GET"):          # the accepted verb has moved before
        status, data = _request(method, url, headers={"Authorization": "Bearer " + token})
        last = (status, data)
        if status in (200, 201):
            jwt = (data.get("result") or {}).get("jwt")
            if jwt:
                return jwt
    raise DeployError(f"upload-token failed ({last[0]}): {str(last[1])[:300]}")


def upload_assets(jwt, files, batch=BATCH_FILES):
    """Stage 2: upload assets as base64. NOTE: no /accounts prefix on this path."""
    url = f"{API_HOST}{API_PREFIX}/pages/assets/upload"
    for i in range(0, len(files), batch):
        payload = []
        for rel, key, data in files[i:i + batch]:
            payload.append({
                "key": key,
                "value": base64.b64encode(data).decode("ascii"),
                "metadata": {"contentType": mimetypes.guess_type(rel)[0]
                             or "application/octet-stream"},
                "base64": True,
            })
        status, data = _request(
            "POST", url, json.dumps(payload).encode(),
            {"Authorization": "Bearer " + jwt, "Content-Type": "application/json"},
            timeout=600)
        if status not in (200, 201):
            raise DeployError(f"asset upload failed ({status}): {str(data)[:400]}")


def upsert_hashes(jwt, keys):
    """Stage 3: confirm the keys so the deployment will accept them."""
    status, data = _request(
        "POST", f"{API_HOST}{API_PREFIX}/pages/assets/upsert-hashes",
        json.dumps({"hashes": list(keys)}).encode(),
        {"Authorization": "Bearer " + jwt, "Content-Type": "application/json"},
        timeout=600)
    if status not in (200, 201):
        raise DeployError(f"upsert-hashes failed ({status}): {str(data)[:400]}")


def build_worker_bundle(modules):
    """Bundle ES modules into a _worker.bundle body (Advanced Mode).

    modules: [(name, source)] — the first entry is the entry point.

    The bundle is itself a multipart body: a `metadata` field naming the
    main module, then one part per module typed application/javascript+module.
    Returns (inner_boundary, body) — the caller MUST send the body with
    Content-Type "multipart/form-data; boundary=<inner_boundary>".
    """
    if not modules:
        return None
    main_name = modules[0][0]
    parts = [("field", "metadata", json.dumps({"main_module": main_name}))]
    for name, source in modules:
        parts.append(("file", name, name, source, "application/javascript+module"))
    return _multipart(parts)


def create_deployment(account_id, project, token, manifest, branch="main",
                      redirects=None, headers_file=None, worker_bundle=None):
    """Stage 4: create the deployment.

    manifest keys carry a LEADING SLASH — "/index.html", not "index.html".
    """
    parts = [
        ("field", "manifest", json.dumps(manifest, separators=(",", ":"))),
        ("field", "branch", branch),
    ]
    if redirects:
        parts.append(("file", "_redirects", "_redirects", redirects, "text/plain"))
    if headers_file:
        parts.append(("file", "_headers", "_headers", headers_file, "text/plain"))
    if worker_bundle:
        inner_boundary, body = worker_bundle
        parts.append(("file", "_worker.bundle", "_worker.bundle", body,
                      "multipart/form-data; boundary=" + inner_boundary))

    boundary, body = _multipart(parts)
    url = (f"{API_HOST}{API_PREFIX}/accounts/{account_id}"
           f"/pages/projects/{project}/deployments")
    status, data = _request(
        "POST", url, body,
        {"Authorization": "Bearer " + token,
         "Content-Type": "multipart/form-data; boundary=" + boundary},
        timeout=600)
    if status not in (200, 201):
        raise DeployError(f"deployment failed ({status}): {str(data)[:400]}")
    return (data.get("result") or {}).get("id")


def poll_deployment(account_id, project, token, deploy_id, timeout=120, interval=5):
    """Wait until the deployment reports files.

    Worth doing: a deployment can return 200 OK with an empty file set. This
    is the last moment to notice before it is live.
    """
    url = (f"{API_HOST}{API_PREFIX}/accounts/{account_id}"
           f"/pages/projects/{project}/deployments/{deploy_id}")
    waited = 0
    last = {}
    while waited < timeout:
        status, data = _request("GET", url, headers={"Authorization": "Bearer " + token})
        res = (data or {}).get("result") or {}
        last = res
        count = res.get("file_count")
        files = res.get("files")
        if (isinstance(count, int) and count > 0) or (isinstance(files, dict) and files):
            return {"file_count": count if isinstance(count, int) else len(files or {}),
                    "status": res.get("status"),
                    "stage": (res.get("latest_stage") or {}).get("name")}
        time.sleep(interval)
        waited += interval
    return {"file_count": last.get("file_count"), "status": last.get("status"),
            "timed_out": True}


# ----------------------------------------------------------------------
#  One call that does all of it
# ----------------------------------------------------------------------
def deploy(directory, account_id, project, token, branch="main",
           worker_modules=None, redirects=None, headers_file=None,
           create_if_missing=True, wait=True):
    """Deploy `directory` to Cloudflare Pages. Returns a result dict.

    Raises DeployError on any failed stage.
    """
    if not os.path.isdir(directory):
        raise DeployError(f"not a directory: {directory}")
    if not account_id or not token:
        raise DeployError("account_id and token are required")

    started = time.time()
    if create_if_missing:
        ensure_project(account_id, project, token, branch)

    files = collect_files(directory)
    if not files:
        raise DeployError(f"no files to deploy in {directory}")
    for rel, data in files:
        if len(data) > MAX_ASSET_BYTES:
            raise DeployError(f"asset too large for Pages: {rel} ({len(data)} bytes)")

    keyed = [(rel, asset_key(data, rel), data) for rel, data in files]

    jwt = get_upload_token(account_id, project, token)
    upload_assets(jwt, keyed)
    upsert_hashes(jwt, [k for _, k, _ in keyed])

    manifest = {"/" + rel: key for rel, key, _ in keyed}
    bundle = build_worker_bundle(worker_modules) if worker_modules else None
    deploy_id = create_deployment(account_id, project, token, manifest, branch,
                                  redirects, headers_file, bundle)

    result = {"ok": True, "deploy_id": deploy_id, "project": project,
              "files": len(keyed), "url": f"https://{project}.pages.dev",
              "seconds": round(time.time() - started, 1)}
    if wait:
        result.update(poll_deployment(account_id, project, token, deploy_id))
        if not result.get("file_count"):
            raise DeployError(f"deployment {deploy_id} came back empty (file_count 0)")
    return result


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("usage: python cf_pages.py <directory> <project-name>")
        print("needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN in the environment")
        raise SystemExit(2)
    print(json.dumps(deploy(
        directory=sys.argv[1],
        project=sys.argv[2],
        account_id=os.environ.get("CLOUDFLARE_ACCOUNT_ID", ""),
        token=os.environ.get("CLOUDFLARE_API_TOKEN", ""),
    ), indent=2))
