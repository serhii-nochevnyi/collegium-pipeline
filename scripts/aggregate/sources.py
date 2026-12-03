"""Viewer-only capture from compiled DEV checkpoint stores, never a grant.

A pinned successful native producer authenticates the archive; no host secret,
arbitrary path, SQL or caller-provided archive can substitute for this capture.
"""

import base64
import hashlib
import json
import lzma
import subprocess
import tarfile
import tempfile
import zlib
from copy import copy
from pathlib import Path

from . import native_state, origin
from .ledger import Denied

MAX_RAW = 64_000_000


def unpack(data):
    if data.startswith(b"\xfd7zXZ\x00"):
        decoder = lzma.LZMADecompressor(memlimit=64 * 1024 * 1024)
        raw = decoder.decompress(data, max_length=MAX_RAW + 1)
        invalid = len(raw) > MAX_RAW or not decoder.eof or decoder.unused_data
    else:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(data, MAX_RAW + 1)
        invalid = (
            len(raw) > MAX_RAW or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
        )
    if invalid:
        raise Denied("source_checkpoint_codec_differ")
    return json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite")))


def archive_bytes(path, store, owner):
    prefix = "checkpoints/delivery/"
    with tarfile.open(path) as archive:
        members = archive.getmembers()
        if len(members) > 4096 or len({m.name for m in members}) != len(members):
            raise Denied("source_checkpoint_archive_differ")
        head_member = archive.getmember(prefix + "head.json")
        if not head_member.isfile() or not 0 < head_member.size <= 4096:
            raise Denied("source_checkpoint_head_differ")
        head = json.load(archive.extractfile(head_member))
        if (
            not isinstance(head, dict)
            or type(head.get("size")) is not int
            or not 0 < head["size"] <= 5_000_000
            or not isinstance(head.get("checkpoint"), str)
            or len(head["checkpoint"]) != 64
            or any(c not in "0123456789abcdef" for c in head["checkpoint"])
        ):
            raise Denied("source_checkpoint_head_differ")
        chunks = []
        for n in range((head["size"] + 119_999) // 120_000):
            member = archive.getmember(prefix + head["checkpoint"] + "/" + str(n))
            if not member.isfile() or not 0 < member.size <= 120_000:
                raise Denied("source_checkpoint_part_differ")
            chunks.append(archive.extractfile(member).read())
    data = b"".join(chunks)
    if len(data) != head["size"] or hashlib.sha256(data).hexdigest() != head["checkpoint"]:
        raise Denied("source_checkpoint_digest_differ")
    snapshot = unpack(data)
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("schema_version") not in {"checkpoint/v1", "checkpoint/v2"}
        or (snapshot.get("identity") or {}).get("automation_id") != owner
    ):
        raise Denied("source_checkpoint_owner_differ")
    return base64.b64decode(snapshot["journal"], validate=True), {
        "state": "captured",
        "store": store,
        "owner": owner,
        "checkpoint": head["checkpoint"],
        "native_grant": False,
    }


def read_snapshot(source, http, *, require_current=False):
    """The entry binds source to its compiled registry before calling this reader."""
    try:
        return capture(source, http, require_current=require_current)
    except Denied:
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        tarfile.TarError,
        subprocess.SubprocessError,
        lzma.LZMAError,
        zlib.error,
    ) as error:
        raise Denied("source_checkpoint_unavailable") from error


def capture(source, http, *, require_current=False):
    if type(require_current) is not bool:
        raise Denied("source_checkpoint_observation_mode_differ")
    http = copy(http)
    http.timeout = 3
    store = source.get("recovery_store") if isinstance(source, dict) else None
    if (
        getattr(http, "origin", None) != origin.DEV
        or source.get("namespace") != "delivery"
        or not isinstance(store, dict)
        or set(store) != {"automation_id", "approved_digest", "owner"}
        or store["owner"] != source["automation_id"]
    ):
        raise Denied("source_checkpoint_registry_differ")
    binding = {k: store[k] for k in ("automation_id", "approved_digest")}
    binding["project_id"] = source["project_id"]
    path, code = native_state.owner_checked(http, binding)
    row, _ = http.request("GET", path)
    target = row.get("target") or {}
    if target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"] or any(
        target.get(k) for k in ("repositories", "mcp_servers", "variables")
    ):
        raise Denied("source_checkpoint_store_scope_differ")
    metadata = native_state.committed(http, binding, allow_advance=not require_current)
    if metadata["state"] != "committed_metadata":
        raise Denied("source_checkpoint_history_missing")
    with tempfile.TemporaryDirectory(prefix="aggregate-source-") as temporary:
        archive = Path(temporary) / "state.tar"
        download_archive(http, path, metadata["version"], archive)
        journal, evidence = archive_bytes(archive, store["automation_id"], store["owner"])
    _, after = native_state.owner_checked(http, binding)
    current = native_state.current_version(http, path)
    if code != after:
        raise Denied("source_checkpoint_code_moved")
    if (
        current is None
        or current["version"] < metadata["version"]
        or current["version"] == metadata["version"]
        and (
            current["written_by_attempt"] != metadata["producer_attempt"]
            or current["committed_at"] != metadata["committed_at"]
        )
    ):
        raise Denied("source_checkpoint_pointer_moved_backwards")
    if require_current and current["version"] != metadata["version"]:
        raise Denied("source_checkpoint_head_changed")
    return journal, {
        **evidence,
        "version": metadata["version"],
        "producer_run": metadata["producer_run"],
        "producer_attempt": metadata["producer_attempt"],
        "code_ref": metadata["code_ref"],
        "authentication": "native_committed_archive",
    }


def download_archive(http, path, version, archive):
    """Fixed DEV native-state GET; caller must authenticate owner/code/producer."""
    import re

    if (
        getattr(http, "origin", None) != origin.DEV
        or not re.fullmatch(r"/api/automations/aut_[a-f0-9]{32}", path)
        or type(version) is not int
        or version < 1
    ):
        raise Denied("source_archive_download_scope_differ")
    config = ["url=" + json.dumps(origin.DEV + path + "/state?version=" + str(version))]
    for name, value in http.headers.items():
        if (
            not isinstance(name, str)
            or not isinstance(value, str)
            or any(c in name + value for c in "\r\n")
        ):
            raise Denied("source_checkpoint_header_differ")
        config.append("header=" + json.dumps(name + ": " + value))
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
            "5",
            "--max-filesize",
            "6000000",
            "--output",
            str(archive),
            "--config",
            "-",
        ],
        input="\n".join(config) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
    )
    if reply.returncode:
        raise Denied("source_checkpoint_capture_failed")
