import json
import os
import sys
from pathlib import Path
_BUNDLE_RUNTIME_SHA256 = '8f0b2f140446fcb45d5f439bbd12dc8cbba14e24bae4dd80bd25b4cf8245e935'
_BUNDLE_RUNTIME = None
_BUNDLE_RUNTIME_ENCODING = 'xz-zip'
_BUNDLE_RUNTIME_TEXT_ENCODING = 'base85'
_BUNDLE_AGGREGATE_SHA256 = 'd631bbee9645788612f7fd339a9b6e02c7b05adac9c5b873e490bb2ff61553e2'

def activate_runtime(root, *, environ=None):
    """Load exact bounded bytes, inline or from the pinned native carrier."""
    global _BUNDLE_RUNTIME
    archive = root / 'runtime.b64'
    import base64
    import hashlib
    import io
    import re
    import tempfile
    import zipfile
    source = root / 'runtime-source.json'
    if source.is_file():
        import runpy
        with source.open('rb') as stream:
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError('Oversized runtime carrier specification')
        spec = json.loads(data)
        if not isinstance(spec, dict) or spec.get('archive_sha256') != _BUNDLE_RUNTIME_SHA256:
            raise ValueError('Runtime carrier differs from the parent archive')
        fetch = runpy.run_path(str(root / 'runtime_source.py'))['fetch']
        environment = os.environ if environ is None else environ
        encoded = fetch(spec, environment.get('PIPELINE_CONTROL_KEY'))
    else:
        try:
            with archive.open('rb') as stream:
                encoded = stream.read(2000001)
        except FileNotFoundError as exc:
            raise ValueError('Bundle runtime archive is required') from exc
    if len(encoded) > 2000000:
        raise ValueError('Oversized bundle runtime')
    if _BUNDLE_RUNTIME_TEXT_ENCODING == 'base85':
        raw = base64.b85decode(encoded)
        if base64.b85encode(raw) != encoded:
            raise ValueError('Noncanonical Base85 bundle runtime')
    elif _BUNDLE_RUNTIME_TEXT_ENCODING == 'base64':
        raw = base64.b64decode(encoded, validate=True)
    else:
        raise ValueError('Unknown bundle runtime text codec')
    if hashlib.sha256(raw).hexdigest() != _BUNDLE_RUNTIME_SHA256:
        raise ValueError('Bundle runtime hash differs')
    if _BUNDLE_RUNTIME_ENCODING == 'xz-zip':
        import lzma
        decoder = lzma.LZMADecompressor(memlimit=64 * 1024 * 1024)
        raw = decoder.decompress(raw, max_length=2000001)
        if len(raw) > 2000000 or not decoder.eof or decoder.unused_data:
            raise ValueError('Oversized or trailing compressed runtime')
    elif _BUNDLE_RUNTIME_ENCODING == 'zlib-zip':
        import zlib
        decoder = zlib.decompressobj()
        raw = decoder.decompress(raw, 2000001)
        if len(raw) > 2000000 or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError('Oversized or trailing compressed runtime')
    with zipfile.ZipFile(io.BytesIO(raw)) as value:
        files = value.infolist()
        if not 1 <= len(files) <= 96 or len({f.filename for f in files}) != len(files) or sum((f.file_size for f in files)) > 2000000 or any((not re.fullmatch('collegium_pipeline/[a-z_]+\\.py', f.filename) for f in files)):
            raise ValueError('Unexpected runtime members')
        if value.testzip() is not None:
            raise ValueError('Corrupt bundle runtime')
    aggregate = None
    if _BUNDLE_AGGREGATE_SHA256:
        import lzma
        with (root / 'aggregate.b85').open('rb') as stream:
            encoded = stream.read(128001)
        if len(encoded) > 128000:
            raise ValueError('Oversized aggregate runtime')
        packed = base64.b85decode(encoded)
        if base64.b85encode(packed) != encoded or hashlib.sha256(packed).hexdigest() != _BUNDLE_AGGREGATE_SHA256:
            raise ValueError('Aggregate runtime hash or encoding differs')
        decoder = lzma.LZMADecompressor(memlimit=64 * 1024 * 1024)
        aggregate = decoder.decompress(packed, max_length=512001)
        if len(aggregate) > 512000 or not decoder.eof or decoder.unused_data:
            raise ValueError('Oversized or trailing aggregate runtime')
        with zipfile.ZipFile(io.BytesIO(aggregate)) as value:
            files = value.infolist()
            names = {f.filename for f in files}
            if not 3 <= len(files) <= 40 or len(names) != len(files) or (not {'scripts/__init__.py', 'scripts/aggregate/__init__.py'} <= names) or (sum((f.file_size for f in files)) > 512000) or any((not re.fullmatch('scripts/(?:__init__|aggregate/[a-z_]+)\\.py', f.filename) for f in files)):
                raise ValueError('Unexpected aggregate runtime members')
            if value.testzip() is not None:
                raise ValueError('Corrupt aggregate runtime')
    _BUNDLE_RUNTIME = tempfile.TemporaryDirectory(prefix='collegium-runtime-')
    target = Path(_BUNDLE_RUNTIME.name) / 'runtime.zip'
    target.write_bytes(raw)
    target.chmod(384)
    sys.path.insert(0, str(target))
    if aggregate is not None:
        target = Path(_BUNDLE_RUNTIME.name) / 'aggregate.zip'
        target.write_bytes(aggregate)
        target.chmod(384)
        sys.path.insert(0, str(target))

def cloud_identity(environ):
    return _hook('cloud_identity', environ)
