"""Collegium script entry point for the packaged serial controller."""

import json
import os
import sys
from pathlib import Path

_BUNDLE_RUNTIME_SHA256 = ""
_BUNDLE_RUNTIME = None
_BUNDLE_RUNTIME_ENCODING = "zip"
_BUNDLE_RUNTIME_TEXT_ENCODING = "base64"
_BUNDLE_AGGREGATE_SHA256 = ""


def activate_runtime(root, *, environ=None):
    """Load exact bounded bytes, inline or from the pinned native carrier."""
    global _BUNDLE_RUNTIME
    archive = root / "runtime.b64"
    import base64
    import hashlib
    import io
    import re
    import tempfile
    import zipfile

    source = root / "runtime-source.json"
    if source.is_file():
        import runpy

        with source.open("rb") as stream:
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError("Oversized runtime carrier specification")
        spec = json.loads(data)
        if not isinstance(spec, dict) or spec.get("archive_sha256") != _BUNDLE_RUNTIME_SHA256:
            raise ValueError("Runtime carrier differs from the parent archive")
        fetch = runpy.run_path(str(root / "runtime_source.py"))["fetch"]
        environment = os.environ if environ is None else environ
        encoded = fetch(spec, environment.get("PIPELINE_CONTROL_KEY"))
    else:
        try:
            with archive.open("rb") as stream:
                encoded = stream.read(2_000_001)
        except FileNotFoundError as exc:
            raise ValueError("Bundle runtime archive is required") from exc
    if len(encoded) > 2_000_000:
        raise ValueError("Oversized bundle runtime")
    if _BUNDLE_RUNTIME_TEXT_ENCODING == "base85":
        raw = base64.b85decode(encoded)
        if base64.b85encode(raw) != encoded:
            raise ValueError("Noncanonical Base85 bundle runtime")
    elif _BUNDLE_RUNTIME_TEXT_ENCODING == "base64":
        raw = base64.b64decode(encoded, validate=True)
    else:
        raise ValueError("Unknown bundle runtime text codec")
    if hashlib.sha256(raw).hexdigest() != _BUNDLE_RUNTIME_SHA256:
        raise ValueError("Bundle runtime hash differs")
    if _BUNDLE_RUNTIME_ENCODING == "xz-zip":
        import lzma

        decoder = lzma.LZMADecompressor(memlimit=64 * 1024 * 1024)
        raw = decoder.decompress(raw, max_length=2_000_001)
        if len(raw) > 2_000_000 or not decoder.eof or decoder.unused_data:
            raise ValueError("Oversized or trailing compressed runtime")
    elif _BUNDLE_RUNTIME_ENCODING == "zlib-zip":
        import zlib

        decoder = zlib.decompressobj()
        raw = decoder.decompress(raw, 2_000_001)
        if (
            len(raw) > 2_000_000
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            raise ValueError("Oversized or trailing compressed runtime")
    with zipfile.ZipFile(io.BytesIO(raw)) as value:
        files = value.infolist()
        if (
            not 1 <= len(files) <= 96
            or len({f.filename for f in files}) != len(files)
            or sum(f.file_size for f in files) > 2_000_000
            or any(not re.fullmatch(r"collegium_pipeline/[a-z_]+\.py", f.filename) for f in files)
        ):
            raise ValueError("Unexpected runtime members")
        if value.testzip() is not None:
            raise ValueError("Corrupt bundle runtime")
    aggregate = None
    if _BUNDLE_AGGREGATE_SHA256:
        import lzma

        with (root / "aggregate.b85").open("rb") as stream:
            encoded = stream.read(128001)
        if len(encoded) > 128000:
            raise ValueError("Oversized aggregate runtime")
        packed = base64.b85decode(encoded)
        if (
            base64.b85encode(packed) != encoded
            or hashlib.sha256(packed).hexdigest() != _BUNDLE_AGGREGATE_SHA256
        ):
            raise ValueError("Aggregate runtime hash or encoding differs")
        decoder = lzma.LZMADecompressor(memlimit=64 * 1024 * 1024)
        aggregate = decoder.decompress(packed, max_length=512001)
        if len(aggregate) > 512000 or not decoder.eof or decoder.unused_data:
            raise ValueError("Oversized or trailing aggregate runtime")
        with zipfile.ZipFile(io.BytesIO(aggregate)) as value:
            files = value.infolist()
            names = {f.filename for f in files}
            if (
                not 3 <= len(files) <= 40
                or len(names) != len(files)
                or not {"scripts/__init__.py", "scripts/aggregate/__init__.py"} <= names
                or sum(f.file_size for f in files) > 512000
                or any(
                    not re.fullmatch(r"scripts/(?:__init__|aggregate/[a-z_]+)\.py", f.filename)
                    for f in files
                )
            ):
                raise ValueError("Unexpected aggregate runtime members")
            if value.testzip() is not None:
                raise ValueError("Corrupt aggregate runtime")
    _BUNDLE_RUNTIME = tempfile.TemporaryDirectory(prefix="collegium-runtime-")
    target = Path(_BUNDLE_RUNTIME.name) / "runtime.zip"
    target.write_bytes(raw)
    target.chmod(0o600)
    sys.path.insert(0, str(target))
    if aggregate is not None:
        target = Path(_BUNDLE_RUNTIME.name) / "aggregate.zip"
        target.write_bytes(aggregate)
        target.chmod(0o600)
        sys.path.insert(0, str(target))


def verify_control(config, integrations, http):
    from collegium_pipeline.cloud_hooks import verify_control as run

    return run(config, integrations, http)


def cloud_identity(environ):
    from collegium_pipeline.cloud_hooks import cloud_identity as run

    return run(environ)


def no_dispatch_accounted(prior, state, automation):
    from collegium_pipeline.cloud_hooks import no_dispatch_accounted as run

    return run(prior, state, automation)


def cloud_delivery(event, state, config, config_path, environ, http, controller, *, profiles=None):
    from collegium_pipeline.cloud_hooks import cloud_delivery as run

    return run(event, state, config, config_path, environ, http, controller, profiles=profiles)


def reconcile_controller(
    config, state, http, key, *, namespace="delivery", profiles=None, current_identity=None
):
    from collegium_pipeline.cloud_hooks import reconcile_controller as run

    return run(
        config,
        state,
        http,
        key,
        namespace=namespace,
        profiles=profiles,
        current_identity=current_identity,
    )


def recovered_attempts_accounted(prior, state, automation):
    from collegium_pipeline.cloud_hooks import recovered_attempts_accounted as run

    return run(prior, state, automation)


def cloud_fence(
    event,
    state,
    environ,
    http,
    *,
    diagnostic=False,
    service=False,
    epic_service=False,
    investigation=False,
    recoverable=False,
):
    from collegium_pipeline.cloud_hooks import cloud_fence as run

    return run(
        event,
        state,
        environ,
        http,
        diagnostic=diagnostic,
        service=service,
        epic_service=epic_service,
        investigation=investigation,
        recoverable=recoverable,
    )


def save_receipt(path, value):
    from collegium_pipeline.cloud_hooks import save_receipt as run

    return run(path, value)


def cloud_service(event, state, config, environ, http, *, working=False, profiles=None):
    from collegium_pipeline.cloud_hooks import cloud_service as run

    return run(event, state, config, environ, http, working=working, profiles=profiles)


def state_probe(event, state, config, environ, http):
    from collegium_pipeline.cloud_hooks import state_probe as run

    return run(event, state, config, environ, http)


def github_recovery_probe(event, state, config, environ, http):
    from collegium_pipeline.cloud_hooks import github_recovery_probe as run

    return run(event, state, config, environ, http)


def recovery_probe(event, state, config, environ, http):
    from collegium_pipeline.cloud_hooks import recovery_probe as run

    return run(event, state, config, environ, http)


def main(event=None, *, root=None, environ=None, http=None):
    environ = os.environ if environ is None else environ
    root = Path(root or Path(__file__).resolve().parent)
    if _BUNDLE_RUNTIME_SHA256:
        activate_runtime(root, environ=environ)
    else:
        sys.path.insert(0, str(root / "src"))
    from collegium_pipeline.bundle_main import main as dispatch

    return dispatch(event, root, environ, http, globals())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError) as exc:
        # Avoid echoing an event, environment or a provider's credential-bearing error.
        print(
            json.dumps({"error": type(exc).__name__, "outcome": "inspect_run_and_journal"}),
            file=sys.stderr,
        )
        if _BUNDLE_RUNTIME is None and _BUNDLE_RUNTIME_SHA256:
            raise SystemExit(
                75 if type(exc).__name__ == "RuntimeSourceUnavailable" else 2
            ) from None
        from collegium_pipeline.automatic_recovery import temporary_failure

        temporary = temporary_failure(exc)
        raise SystemExit(75 if temporary else 2) from None
