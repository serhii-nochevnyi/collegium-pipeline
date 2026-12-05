"""Pre-runtime Viewer fetch from a retained, digest-named DEV code carrier.

Only standard-library code is used. Returned bytes are the pinned Base85 archive;
the caller retains the original bounded XZ/ZIP/module verification afterwards.
"""

import base64
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

DEV = "https://agentic-platform.infrateam-dev.xyz"
MAX_JSON = 2_000_000


class RuntimeSourceUnavailable(RuntimeError):
    """A retryable read failed before any runtime or paid work was launched."""


def generation_name(digest):
    return "runtime-" + base64.b32encode(bytes.fromhex(digest)).decode().rstrip("=").lower()


def archive_path(digest):
    return "runtimes/" + digest + "/runtime.b64"


def entry_path(digest):
    return "runtimes/" + digest + "/entry.py"


def sha(value):
    return hashlib.sha256(value).hexdigest()


def file_digest(files):
    return sha(json.dumps(files, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def get_json(path, key):
    if not isinstance(key, str) or not key or any(c in key for c in "\r\n"):
        raise ValueError("Runtime carrier requires its native project key")
    if not re.fullmatch(
        r"/api/automations(?:\?project_id=prj_[a-f0-9]{32}|/aut_[a-f0-9]{32}(?:/code)?)", path
    ):
        raise ValueError("Runtime carrier path differs")
    with tempfile.TemporaryDirectory(prefix="runtime-viewer-") as temporary:
        output = Path(temporary) / "reply.json"
        config = (
            "\n".join(
                (
                    "url=" + json.dumps(DEV + path),
                    "header=" + json.dumps("X-Api-Key: " + key),
                    'header="Accept: application/json"',
                )
            )
            + "\n"
        )
        try:
            reply = subprocess.run(
                [
                    "curl",
                    "--disable",
                    "--silent",
                    "--show-error",
                    "--fail",
                    "--proto",
                    "=https",
                    "--max-time",
                    "10",
                    "--max-filesize",
                    str(MAX_JSON),
                    "--write-out",
                    "%{http_code}",
                    "--output",
                    str(output),
                    "--config",
                    "-",
                ],
                input=config,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeSourceUnavailable("Runtime carrier Viewer request timed out") from None
        except OSError:
            raise ValueError("Runtime carrier Viewer client is unavailable") from None
        status = reply.stdout.strip()
        if reply.returncode in {6, 7, 28, 52, 56} or status == "429" or status.startswith("5"):
            raise RuntimeSourceUnavailable("Runtime carrier Viewer temporarily unavailable")
        if reply.returncode or status != "200":
            raise ValueError("Runtime carrier Viewer request refused")
        with output.open("rb") as handle:
            data = handle.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            raise ValueError("Runtime carrier metadata exceeds its bound")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("Runtime carrier metadata is not an object")
        return value


def checked_spec(spec):
    if (
        not isinstance(spec, dict)
        or set(spec)
        != {"schema_version", "server", "project_id", "name", "archive_sha256", "files_digest"}
        or spec["schema_version"] != "runtime-source/v1"
        or spec["server"] != DEV
        or not isinstance(spec["project_id"], str)
        or not re.fullmatch(r"prj_[a-f0-9]{32}", spec["project_id"])
        or any(
            not isinstance(spec[k], str) or not re.fullmatch(r"[a-f0-9]{64}", spec[k])
            for k in ("archive_sha256", "files_digest")
        )
        or spec["name"] != generation_name(spec["archive_sha256"])
    ):
        raise ValueError("Runtime carrier specification differs")


def fetch_parts(spec, key, get):
    if (
        set(spec) != {"schema_version", "server", "project_id", "archive_sha256", "parts"}
        or spec["schema_version"] != "runtime-source/v2"
        or spec["server"] != DEV
        or not isinstance(spec["project_id"], str)
        or not re.fullmatch(r"prj_[a-f0-9]{32}", spec["project_id"])
        or not isinstance(spec["archive_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", spec["archive_sha256"])
        or not isinstance(spec["parts"], list)
        or not 2 <= len(spec["parts"]) <= 8
    ):
        raise ValueError("Runtime parts specification differs")
    for part in spec["parts"]:
        checked_spec(part)
        if any(part[k] != spec[k] for k in ("server", "project_id")):
            raise ValueError("Runtime parts leave their parent scope")
    spec = json.loads(json.dumps(spec))
    chunks, total = [], 0
    for part in spec["parts"]:
        chunk = fetch(part, key, get=get)
        total += len(chunk)
        if total > 2_000_000:
            raise ValueError("Runtime parts exceed the existing encoded bound")
        chunks.append(chunk)
    encoded = b"".join(chunks)
    raw = base64.b85decode(encoded)
    if base64.b85encode(raw) != encoded or sha(raw) != spec["archive_sha256"]:
        raise ValueError("Runtime parts archive digest differs")
    return encoded


def fetch(spec, key, *, get=None):
    if isinstance(spec, dict) and spec.get("schema_version") == "runtime-source/v2":
        return fetch_parts(spec, key, get)
    checked_spec(spec)
    spec = json.loads(json.dumps(spec))
    get = (lambda path: get_json(path, key)) if get is None else get
    listing = get("/api/automations?project_id=" + spec["project_id"])
    rows = listing.get("automations")
    if not isinstance(rows, list) or len(rows) > 1024:
        raise ValueError("Runtime carrier project listing differs")
    selected = [
        r
        for r in rows
        if isinstance(r, dict)
        and r.get("project_id") == spec["project_id"]
        and r.get("name") == spec["name"]
    ]
    if (
        len(selected) != 1
        or not isinstance(selected[0].get("id"), str)
        or not re.fullmatch(r"aut_[a-f0-9]{32}", selected[0]["id"])
    ):
        raise ValueError("Runtime carrier is missing or ambiguous")
    path = "/api/automations/" + selected[0]["id"]
    row = get(path)
    if not isinstance(row, dict) or not isinstance(row.get("target"), dict):
        raise ValueError("Runtime carrier scope differs")
    target = row["target"]
    if (
        row.get("id") != selected[0]["id"]
        or row.get("project_id") != spec["project_id"]
        or row.get("name") != spec["name"]
        or row.get("status") != "paused"
        or target.get("kind") != "script"
        or target.get("command") != "python3 " + entry_path(spec["archive_sha256"])
        or any(target.get(k) for k in ("secrets", "variables", "repositories", "mcp_servers"))
    ):
        raise ValueError("Runtime carrier scope or paused state differs")
    code = get(path + "/code")
    if not isinstance(code, dict) or not isinstance(code.get("current"), dict):
        raise ValueError("Runtime carrier code differs")
    current = code["current"]
    files = current.get("files")
    if (
        type(current.get("version")) is not int
        or current["version"] < 1
        or not isinstance(files, dict)
        or set(files) != {archive_path(spec["archive_sha256"]), entry_path(spec["archive_sha256"])}
        or any(not isinstance(v, str) for v in files.values())
        or sum(len(v.encode()) for v in files.values()) > 256_000
        or file_digest(files) != spec["files_digest"]
    ):
        raise ValueError("Runtime carrier code does not match the reviewed files")
    encoded = files[archive_path(spec["archive_sha256"])].encode()
    raw = base64.b85decode(encoded)
    if base64.b85encode(raw) != encoded or sha(raw) != spec["archive_sha256"]:
        raise ValueError("Runtime carrier archive digest differs")
    return encoded
