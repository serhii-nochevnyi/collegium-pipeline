import json
import os
import sys
from pathlib import Path
_BUNDLE_RUNTIME_SHA256 = '08ec0c7d9cf97d76f36af9ff9b3b3602e6d840ea3673ca041238fbd2e2ed94d9'
_BUNDLE_RUNTIME = None
_BUNDLE_RUNTIME_ENCODING = 'xz-zip'
_BUNDLE_RUNTIME_TEXT_ENCODING = 'base85'

def activate_runtime(root):
    """Load the exact bounded source archive; no downloads or extraction."""
    global _BUNDLE_RUNTIME
    archive = root / 'runtime.b64'
    import base64
    import hashlib
    import io
    import re
    import tempfile
    import zipfile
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
    _BUNDLE_RUNTIME = tempfile.TemporaryDirectory(prefix='collegium-runtime-')
    target = Path(_BUNDLE_RUNTIME.name) / 'runtime.zip'
    target.write_bytes(raw)
    target.chmod(384)
    sys.path.insert(0, str(target))

def cloud_identity(environ):
    from collegium_pipeline.cloud_hooks import cloud_identity as run
    return run(environ)
