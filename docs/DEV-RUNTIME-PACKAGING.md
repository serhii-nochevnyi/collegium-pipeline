# Runtime transport packaging

The installed script receives the exact compressed source archive plus its pinned
entry point. New builds use canonical Base85 text for the same XZ/ZIP bytes, reducing
code.files usage without removing modules, policy checks or evidence handling.
The historical transport path `controller/runtime.b64` stays stable for bundle
copy/reference compatibility. `_BUNDLE_RUNTIME_TEXT_ENCODING` explicitly selects
`base85` or the legacy default `base64`; the filename does not select the decoder.

The compressed-byte SHA256, bounded decompression and ZIP/module validation remain
unchanged. Base85 decoding is verified by exact re-encoding before the hash check;
this works on Python3.12 without using the Python3.15-only canonical argument.
Unknown codecs and noncanonical text are rejected. Historical Base64 ZIP/XZ bundles
still load, and QA archive repacking preserves its source bundle's text codec.
No checkpoint, admission configuration, worker model/effort, permission or secret
format changes. This frees runtime capacity for the remaining epic/event modules.
