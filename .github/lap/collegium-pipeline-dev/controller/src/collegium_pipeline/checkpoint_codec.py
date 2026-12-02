"""Bounded, content-addressed journal-block and artifact checkpoint transfers."""

import base64
import hashlib
import hmac
import json
import lzma
import re
import shutil
import zlib
from pathlib import Path
from uuid import UUID

BLOCK = 4096
PART = 120_000
MAX_RAW = 64_000_000
CHECKPOINT_XZ_V2 = True
STATE_BUDGET = 4_500_000  # Leave room below the observed 5 MB archive/write ceiling.


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pack(value, *, legacy=False):
    raw = canonical(value)
    if len(raw) > MAX_RAW:
        raise ValueError("Checkpoint transfer exceeds raw bound")
    return zlib.compress(raw, 9) if legacy else lzma.compress(raw, preset=6)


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
        raise ValueError("Invalid bounded checkpoint transfer")
    return json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Nonfinite")))


def metadata_checked(metadata):
    fields = {"schema_version", "identity", "config_digest", "operation"}
    version = metadata.get("schema_version")
    if version == "checkpoint/v2":
        fields |= {"epic_origin", "epic_origins"}
    if version not in {"checkpoint/v1", "checkpoint/v2"} or set(metadata) != fields:
        raise ValueError("Checkpoint metadata differs")
    if version == "checkpoint/v2":
        origins = metadata["epic_origins"]
        if not isinstance(origins, list) or not origins:
            raise ValueError("Derived checkpoint needs its template origin manifest")
        roots = []
        for origin in origins:
            if (
                not isinstance(origin, dict)
                or set(origin) != {"schema_version", "template_digest", "root_id"}
                or origin["schema_version"] != "epic-origin/v1"
                or not isinstance(origin["template_digest"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", origin["template_digest"])
            ):
                raise ValueError("Invalid checkpoint template origin")
            try:
                root = str(UUID(origin["root_id"]))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError("Invalid checkpoint epic UUID") from exc
            if root != origin["root_id"]:
                raise ValueError("Invalid checkpoint epic UUID")
            roots.append(root)
        if roots != sorted(set(roots)) or (
            metadata["epic_origin"] is not None and metadata["epic_origin"] not in origins
        ):
            raise ValueError("Checkpoint template origin membership differs")
    return metadata


def index(value):
    # A download may index a journal/artifact-only cache stub. Full wire
    # metadata is checked by delta/apply, not by this content manifest.
    if value.get("schema_version") not in {"checkpoint/v1", "checkpoint/v2"}:
        raise ValueError("Incremental transfer requires a versioned checkpoint")
    journal = base64.b64decode(value["journal"], validate=True)
    return {
        "pages": [sha(journal[n : n + BLOCK]) for n in range(0, len(journal), BLOCK)],
        "artifacts": sorted(value["artifacts"]),
    }


def delta(value, known=None):
    metadata = metadata_checked(
        {k: v for k, v in value.items() if k not in {"journal", "artifacts"}}
    )
    known = known or {"pages": [], "artifacts": []}
    journal = base64.b64decode(value["journal"], validate=True)
    pages = known["pages"]
    existing = set(known["artifacts"])
    return {
        "metadata": metadata,
        "journal_size": len(journal),
        "pages": {
            str(n // BLOCK): base64.b64encode(journal[n : n + BLOCK]).decode()
            for n in range(0, len(journal), BLOCK)
            if n // BLOCK >= len(pages) or sha(journal[n : n + BLOCK]) != pages[n // BLOCK]
        },
        "artifact_ids": sorted(value["artifacts"]),
        "artifacts": {k: v for k, v in value["artifacts"].items() if k not in existing},
    }


def apply(base, change):
    if set(change) != {"metadata", "journal_size", "pages", "artifact_ids", "artifacts"}:
        raise ValueError("Unknown checkpoint delta fields")
    size = change["journal_size"]
    if type(size) is not int or not 0 <= size <= MAX_RAW:
        raise ValueError("Invalid journal size")
    prior = base64.b64decode(base.get("journal", ""), validate=True)
    count = (size + BLOCK - 1) // BLOCK
    if any(not re.fullmatch(r"0|[1-9][0-9]*", k) or int(k) >= count for k in change["pages"]):
        raise ValueError("Invalid journal block index")
    journal = bytearray()
    for n in range(count):
        data = (
            base64.b64decode(change["pages"][str(n)], validate=True)
            if str(n) in change["pages"]
            else prior[n * BLOCK : (n + 1) * BLOCK]
        )
        if len(data) != min(BLOCK, size - n * BLOCK):
            raise ValueError("Missing or invalid journal block")
        journal.extend(data)
    ids = change["artifact_ids"]
    if (
        not isinstance(ids, list)
        or len(ids) != len(set(ids))
        or any(not isinstance(k, str) or not re.fullmatch(r"[a-f0-9]{64}", k) for k in ids)
    ):
        raise ValueError("Invalid checkpoint artifact manifest")
    if set(change["artifacts"]) - set(ids):
        raise ValueError("Unreferenced transferred artifact")
    available = {**base.get("artifacts", {}), **change["artifacts"]}
    artifacts = {}
    for key in ids:
        if key not in available or sha(canonical(available[key])) != key:
            raise ValueError("Missing or changed content-addressed artifact")
        artifacts[key] = available[key]
    metadata = metadata_checked(change["metadata"])
    return {
        **metadata,
        "journal": base64.b64encode(journal).decode(),
        "artifacts": artifacts,
    }


def _head_value(root, head):
    if head is None:
        return {}
    data = b"".join(
        (root / head["checkpoint"] / str(n)).read_bytes()
        for n in range((head["size"] + PART - 1) // PART)
    )
    if len(data) != head["size"] or sha(data) != head["checkpoint"]:
        raise ValueError("Stored checkpoint hash differs")
    return unpack(data)


def _prune(root, keep):
    for path in root.iterdir():
        if path.is_dir() and path.name not in keep:
            shutil.rmtree(path)


def _budget(root, extra_bytes, extra_files):
    files = [p for p in root.parent.rglob("*") if p.is_file()]
    # Archive headers, metadata and one in-progress atomic file get reserved too.
    return (
        sum(p.stat().st_size for p in files)
        + extra_bytes
        + (len(files) + extra_files) * 2048
        + 65_536
        + PART
        <= STATE_BUDGET
    )


def _write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def _index_reply(value):
    try:
        data = pack(index(value))
    except (KeyError, ValueError, TypeError):
        return None
    return base64.b64encode(data).decode() if len(data) <= PART else None


def store_dispatch(legacy, event, directory, owner, key):
    signed = dict(event)
    signature = signed.pop("mac", "")
    if not key or not hmac.compare_digest(
        hmac.new(key.encode(), canonical(signed), hashlib.sha256).hexdigest(), str(signature)
    ):
        raise ValueError("Checkpoint authentication refused")
    if (
        signed.get("owner") != owner
        or not re.fullmatch(r"[a-f0-9]{32}", signed.get("request_id", ""))
        or signed.get("namespace") not in {"delivery", "diagnostic", "service"}
    ):
        raise ValueError("Checkpoint identity differs")
    root = Path(directory) / signed["namespace"]
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    head_path = root / "head.json"
    head = json.loads(head_path.read_text()) if head_path.exists() else None
    action = signed["action"]
    result = {
        "owner": owner,
        "namespace": signed["namespace"],
        "request_id": signed["request_id"],
        "head": head,
        "protocol": "checkpoint-delta/v1",
    }
    if action == "read_delta":
        if not head or signed["checkpoint"] != head["checkpoint"]:
            raise ValueError("Checkpoint read head changed")
        stream = pack(delta(_head_value(root, head), signed["known"]))
        n = signed["index"]
        if type(n) is not int or not 0 <= n < (len(stream) + PART - 1) // PART:
            raise ValueError("Invalid delta part")
        return {
            **result,
            "size": len(stream),
            "transfer_digest": sha(stream),
            "data": base64.b64encode(stream[n * PART : (n + 1) * PART]).decode(),
        }
    if action not in {"apply", "delta_begin", "delta_chunk", "delta_finish"}:
        if action == "begin":
            if signed["parent"] != (head["checkpoint"] if head else None):
                raise ValueError("Checkpoint CAS parent changed")
            if not re.fullmatch(r"[a-f0-9]{64}", signed["checkpoint"]) or (
                type(signed["size"]) is not int or not 0 < signed["size"] <= 8_000_000
            ):
                raise ValueError("Invalid checkpoint identity or size")
            keep = {signed["checkpoint"], head["checkpoint"] if head else None}
            _prune(root, keep)
            if not _budget(root, signed["size"], (signed["size"] + PART - 1) // PART):
                return {**result, "refused": "state_budget_exceeded"}
        answer = legacy(event, directory, owner, key)
        if action == "head":
            answer.update(protocol=result["protocol"], index=_index_reply(_head_value(root, head)))
        return answer
    checkpoint = signed["checkpoint"]
    if not re.fullmatch(r"[a-f0-9]{64}", checkpoint):
        raise ValueError("Invalid checkpoint ID")
    if head and head["checkpoint"] == checkpoint:
        return {**result, "committed": True, "index": _index_reply(_head_value(root, head))}
    if signed["parent"] != (head["checkpoint"] if head else None):
        raise ValueError("Checkpoint CAS parent changed")
    pending_path = root / "delta-pending.json"
    upload = root / ("upload-" + checkpoint)
    if action in {"apply", "delta_begin"}:
        _prune(root, {head["checkpoint"] if head else None, upload.name})
        full_size = signed["full_size"]
        size = signed["size"]
        if (
            type(full_size) is not int
            or type(size) is not int
            or not (0 < full_size <= 8_000_000 and 0 < size <= 8_000_000)
        ):
            raise ValueError("Invalid transfer size")
        if not _budget(root, full_size + size, (full_size + size) // PART + 4):
            return {**result, "refused": "state_budget_exceeded"}
        if action == "delta_begin":
            upload.mkdir(mode=0o700, exist_ok=True)
            _write(
                pending_path,
                canonical(
                    {
                        k: signed[k]
                        for k in ("checkpoint", "parent", "full_size", "size", "transfer_digest")
                    }
                ),
            )
            return result
    else:
        pending = json.loads(pending_path.read_text())
        if any(pending[k] != signed[k] for k in ("checkpoint", "parent")):
            raise ValueError("Delta upload differs")
        if action == "delta_chunk":
            n = signed["index"]
            if type(n) is not int or not 0 <= n < (pending["size"] + PART - 1) // PART:
                raise ValueError("Invalid delta chunk")
            data = base64.b64decode(signed["data"], validate=True)
            if len(data) != min(PART, pending["size"] - n * PART):
                raise ValueError("Delta chunk length differs")
            path = upload / str(n)
            if path.exists() and path.read_bytes() != data:
                raise ValueError("Immutable delta chunk changed")
            _write(path, data)
            return result
        signed = {**signed, **pending}
    stream = (
        base64.b64decode(signed["data"], validate=True)
        if action == "apply"
        else b"".join(
            (upload / str(n)).read_bytes() for n in range((signed["size"] + PART - 1) // PART)
        )
    )
    if len(stream) != signed["size"] or sha(stream) != signed["transfer_digest"]:
        raise ValueError("Delta transfer hash differs")
    value = apply(_head_value(root, head), unpack(stream))
    data = pack(value)
    if len(data) != signed["full_size"] or sha(data) != checkpoint:
        raise ValueError("Reconstructed checkpoint hash differs")
    if not _budget(root, len(data), (len(data) + PART - 1) // PART + 1):
        return {**result, "refused": "state_budget_exceeded"}
    folder = root / checkpoint
    folder.mkdir(mode=0o700, exist_ok=True)
    for n in range((len(data) + PART - 1) // PART):
        _write(folder / str(n), data[n * PART : (n + 1) * PART])
    new_head = {"checkpoint": checkpoint, "parent": signed["parent"], "size": len(data)}
    _write(head_path, canonical(new_head))
    # Only the current head is readable. Old data and interrupted uploads are unreachable.
    _prune(root, {checkpoint})
    pending_path.unlink(missing_ok=True)
    (root / "pending.json").unlink(missing_ok=True)
    return {**result, "head": new_head, "committed": True, "index": _index_reply(value)}
