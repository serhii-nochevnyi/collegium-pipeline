"""Bounded lossless transport for repeated installed delivery profile settings."""

import base64
import hashlib
import json
import lzma

from .domain import PolicyError

FILE = "profiles.b85"
NAMES = frozenset(
    {
        "epic-settings.json",
        "epic-templates.json",
        "epic-service-settings.json",
        "epic-service-v1-settings.json",
        "working-settings.json",
        "service-quality-settings.json",
        "working-quality-settings.json",
        "working-artifacts-settings.json",
    }
)


def checked(values):
    if (
        not isinstance(values, dict)
        or not values
        or set(values) - NAMES
        or any(
            not isinstance(text, str) or not isinstance(json.loads(text), dict)
            for text in values.values()
        )
        or sum(len(text.encode()) for text in values.values()) > 256000
    ):
        raise PolicyError("Packed profiles must be bounded exact installed settings")
    return values


def pack(values):
    raw = json.dumps(checked(values), sort_keys=True, separators=(",", ":")).encode()
    return json.dumps(
        {
            "encoding": "xz-base85-json/v1",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "data": base64.b85encode(lzma.compress(raw, preset=6)).decode(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def unpack(text):
    if not isinstance(text, str) or len(text.encode()) > 64000:
        raise PolicyError("Packed profile transport exceeds its budget")
    value = json.loads(text)
    if (
        not isinstance(value, dict)
        or set(value) != {"encoding", "sha256", "data"}
        or value["encoding"] != "xz-base85-json/v1"
    ):
        raise PolicyError("Unknown profile transport")
    decoder = lzma.LZMADecompressor(memlimit=64000000)
    raw = decoder.decompress(base64.b85decode(value["data"]), max_length=512001)
    if (
        len(raw) > 512000
        or not decoder.eof
        or decoder.unused_data
        or hashlib.sha256(raw).hexdigest() != value["sha256"]
    ):
        raise PolicyError("Packed profiles are incomplete or changed")
    return checked(json.loads(raw))


def materialize(root):
    path = root / FILE
    if not path.exists():
        return
    for name, text in unpack(path.read_text()).items():
        target = root / name
        if (
            target.is_symlink()
            or target.exists()
            and (not target.is_file() or target.read_text() != text)
        ):
            raise PolicyError("Materialized settings differ from the installed profile transport")
        if not target.exists():
            target.write_text(text)


def installed_file(files, name):
    if name in files:
        return files[name]
    if not name.startswith("controller/") or name.removeprefix("controller/") not in NAMES:
        raise PolicyError("Installed delivery profile file is missing")
    return unpack(files["controller/" + FILE])[name.removeprefix("controller/")]
