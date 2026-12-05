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

## Immutable chunk carriers (DEV)

The current generation reaches 255980 of the 256000-byte code.files ceiling.
Further delivery/recovery features require capacity without removing source,
changing compression policy, weakening verification, or rewriting retained code.
The build/Viewer extension is implemented and locally checked. It is not published,
installed or natively accepted yet.

### Contract and boundaries

Keep runtime-source/v1 and its resource definition/path/name unchanged. A generation
whose Base85 archive plus inert entry fits one resource continues to use v1.
For a larger archive use runtime-source/v2, an ordered list of ordinary v1
carrier specifications. Split canonical Base85 text at 250000-byte boundaries
(a multiple of five). Each part is independently canonical Base85, digest-named
by its decoded bytes, and stored with the unchanged inert entry/definition.
Identical content uses the same immutable resource; no chunk is an executable
or an authority to run an agent or mutate an external service.

The v2 parent specification contains exactly schema_version, server, project_id,
archive_sha256, and parts. Each part is a complete v1 specification from the same
DEV server/project. Accept two through eight v1 parts only; nested v2 is refused.
The parent code pins the SHA256 of the entire compressed archive as before.
Authenticate each part through the existing paused native Viewer/resource/code
checks, concatenate in pinned order, check the unchanged 2000000-byte encoded
bound, canonical Base85, and the complete archive digest before returning any
bytes to the existing loader. That loader still applies its 64MiB decoder limit,
2000000-byte archive/uncompressed-source bounds, 96-member allowlist, and module
checks. Keep the 4096-byte specification limit and 2000000-byte Viewer JSON bound.
Every carrier and parent separately remains within 256000 code.files bytes.

Keep all reviewed generations and their exact files in retained bundles. A part
uses existing v1 naming and file layout, so retention can verify/copy it using
its existing content-addressed definition rather than reinterpret an old resource.
No old generation is rebound or replaced. Build staging must remain transactional:
a refused build preserves the previous candidate; incomplete Viewer reads never
import the runtime or launch paid work. PROD cutover stays prohibited.

### Implementation sequence and evidence

1. Extract the existing build-only single-carrier writer without changing its v1
   output. Add bounded v2 partitioning in prepare_generation only when needed.
2. Factor v1 specification validation for reuse before network access. Add v2
   validation and ordered composition through the existing v1 Viewer fetch; retain
   temporary/unavailable error typing and credential transport.
3. Exercise one oversized two-part archive through real builder declarations and
   Viewer-shaped metadata, then the existing bounded archive loader. Confirm exact
   bytes, script budgets, paused declarations and absence of dispatch requests.
4. Exercise retained v1 plus v2 generations and repeated build, preserving original
   files/definitions and resource identity. Keep current v1 regressions unchanged.
5. Cover missing/reordered/modified parts with a few targeted contract checks; no
   broad fuzz campaign. Verify source-complete DEV bundle and actual per-resource
   sizes after the next recovery feature; retain all 20 reviewed runtime files.
6. Finish the legacy Jira projection recovery claim, then independently review the
   whole implementation before publication. Native Viewer/key access, installation
   and complete A01–A20 acceptance remain separate required evidence. DEV sync500
   is not resolved by packaging and must not be reported as fixed.

### Local implementation evidence

An oversized two-part archive round-trips through actual builder declarations,
Viewer-shaped responses and the existing bounded loader, retaining exact ZIP bytes.
Every carrier remains paused/unprivileged and within 256000 bytes; no /run request
occurs. Repeated build and clean retention preserve the old v1 resource and v2
parts byte for byte. Missing, reordered or modified parts fail before an archive
is returned; a foreign-project part is refused before network access. The old
single-carrier builder rejects the same oversized archive at its code.files limit.
The unchanged v1 regression suite also passes.

The initial complete DEV bundle fit a single v1 carrier (255980 bytes). Adding
legacy Jira projection recovery exercised its real v2 transition: two parts,
33 paused declarations and a maximum resource size of 250075 bytes. All 96 runtime
and 40 aggregate source members are exact, and all 20 reviewed runtime files remain.
The actual built entry reassembles this complete source archive through six
Viewer-shaped fixture requests and loads the identical ZIP through its unchanged
bounded loader. No archive pins or decoding/module limits were substituted.
These are local component/build observations, not evidence of installed Viewer/key
access, completed CI, native migration acceptance, or a resolved installation sync.

### Review10 preflight verification (2026-12-05)

The actual multipart preflight entry point previously raised `KeyError: name`
after activation. It now emits `runtime-preflight/v2` with the ordered `carriers`
list for v2 sources; the existing v1 schema and `carrier` field remain unchanged.
The multipart fixture invokes the real preflight through Viewer-shaped GETs and
checks the archive/ZIP digest, member count and no core import/dispatch.
36 focused native-broker/runtime tests pass; lint and compile checks pass.
This is local verification, not native key access or an installed bundle proof.

### Standalone QA selection (2026-12-05)

The QA manifest executes the pilot and mailbox entry points. Its archive omits
only bundle_main, cloud_service, working_service and working_epic while adding
the candidate-recovery modules. Those generic entry/service fixtures are outside
this standalone manifest's commands. All aggregate recovery/migration guards,
epic_service authorization and shutdown_service worker checks remain.
The resulting QA archive has 96 members; builds now refuse excess membership
before publication. The full main DEV archive and bootstrap limit of 96 members are unchanged.
The actual QA build verifies source bytes and isolated core+aggregate ZIP imports,
including the history detector; this is not native execution acceptance.

### Standalone PDF build helpers (2026-12-05)

The PDF-15606 and PDF-16414 v3 packaging helpers now use the same bounded
immutable runtime-resource packager with their own project identity. They carry
the full pinned aggregate archive, retain previous staged resource generations
and check complete scripts after resource selection. A refused staged build
preserves the prior artifact. Source helper changes do not run either product
pilot, invoke external review or change any product PR. Both actual builds
verify paused resources, unchanged claimed IDs, at most 256,000 bytes per script, correct
project/archive hashes and at most 96 source modules.

The standalone PDF helpers require explicit `runtime_cutover=True` or the
`--runtime-cutover` CLI flag before changing to Viewer-backed resources. A normal
rebuild refuses this transition and preserves the previous staged bundle. The
flag selects the transition; it does not claim that native preflight has passed.

### Manifest-selected native preflight

Every explicitly selected runtime-resource build now includes a paused
`pipeline-runtime-check-*` script. Its stable name derives from the project
and parent resource names; its managed code updates with the bundle. It copies
the actual parent loader, current source specification, source fetcher and pinned
aggregate archive, then runs the current preflight entry. It has only the
project control key and no repository, MCP or variable grants.
The multipart test invokes the declared entry function and files through
Viewer-shaped read fixtures. It checks ordered carriers, ZIP and archive hashes,
membership and no dispatch. CLI retry exits are exercised separately in child
processes. The preflight reports imports observed during its own startup. This proves
packaging, not installed key access. Generated release files must be refreshed
from this builder before publication; retained digest runtime files stay intact.

The current preserved DEV release requires `scripts/build_bundle.py --runtime-cutover --release`
to omit the build-only
`controller/runtime.b64` mirror after thin-parent packaging. The builder first
checks that no automation references the mirror, that the pinned carrier parts
reconstruct it exactly, and that their declarations and digests match. It keeps
all current and retained `runtimes/` files and declarations. Inline builds retain
their archive. This changes neither the runtime codec nor the platform byte caps.
