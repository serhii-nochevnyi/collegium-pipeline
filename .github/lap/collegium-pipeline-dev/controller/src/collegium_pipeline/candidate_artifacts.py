"""Bounded UTF-8 candidate transfer; file bytes never travel through model prose."""

import base64
import hashlib
import json
import re
import zlib

MAX_BYTES = 1_000_000


def decode_candidate(value):
    if (
        value.get("schema_version") != "candidate-export/v1"
        or value.get("encoding") != "zlib-base64"
    ):
        raise ValueError("Unknown candidate encoding")
    packed = base64.b64decode(value["data"], validate=True)
    if len(packed) > MAX_BYTES:
        raise ValueError("Candidate exceeds transfer bound")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(packed, MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError("Invalid candidate compression")
    if len(raw) != value["raw_bytes"] or hashlib.sha256(raw).hexdigest() != value["sha256"]:
        raise ValueError("Candidate digest differs")
    files = json.loads(raw)
    if (
        not isinstance(files, dict)
        or not files
        or any(
            not isinstance(p, str) or not isinstance(t, str) or "\x00" in t
            for p, t in files.items()
        )
    ):
        raise ValueError("Expected regular UTF-8 candidate files")
    return files


def read_envelope(text):
    """Claude Read's line numbers are presentation, not file contents."""
    return json.loads("\n".join(re.sub(r"^\s*\d+\t", "", s) for s in text.splitlines()))
