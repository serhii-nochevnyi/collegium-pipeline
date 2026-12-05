import base64
import hashlib
import hmac
import json
import re
import sqlite3
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .config import config_digest
from .domain import PolicyError, digest
from .native_broker import binding_digest

CHUNK = 120_000
MAX_RAW = 64_000_000
MAX_COMPRESSED = 8_000_000

STORE_RETENTION_PATCH = (
    "        # Keep the readable head and the incoming upload within the transport quota.\n"
    """        keep = {checkpoint, head["checkpoint"] if head else None}
        for path in root.iterdir():
            if path.is_dir() and path.name not in keep:
                shutil.rmtree(path)
"""
)

OPTIMIZED_SCRIPT_SHA = "d266a8ad8d8ee66d7940fc065ef92a3a7fe560f869058884955114dd116bcd19"
LEGACY_OPTIMIZED_CODEC_SHA = "0bce41c6eb1ddf52712b49b764a83a86a090221275b267def488a93dcfbad826"

XZ_V2_CODEC_SHA = "bdf5adcd06c43c84068408e9410df8d71d509239fe9ee86d662d085ecc20445e"
OPTIMIZED_CODEC_SHA = "4f6b00d976a168a3be3bcf5499670234b62f47ce4579226f5b10221c793988e8"
ORIGIN_CODEC_SHA = "4bb54e2b9700409350109a4317d2f23d45a93057472852ea1940f39d6072ee3c"
ORIGIN_STORE_UPGRADES = {
    "078c52039c0eea66ebba21e977a5bc7be48a15c17da959125fdc86e517ae891d": (
        "2f8213175b1d4e13bf09935e7eb917951fbde2d0309dbb437118f881da1d789b"
    ),
    "c6f861f00aaac0da1d47e755f461b6c6a07912bfaacff3c013e60948b37474c4": (
        "2f8213175b1d4e13bf09935e7eb917951fbde2d0309dbb437118f881da1d789b"
    ),
}
QA_STORE_BINDING_V1 = "83424ccd4406c084ecfbfc4f6379e7a06765925b1317040420566a3d692cfc69"
QA_STORE_BINDING_V2 = "b569050a5133359f09ef3b3dbfe996f49d58a07f97df5a50e1b63075b2519d34"
QA_STORE_BINDING_V3 = "6ca9a6db76e28aeb0137013a2f8f976f5e46f4d0f479c2eb177bb335ab1c64f8"
APPROVED_STORE_UPGRADES = {
    QA_STORE_BINDING_V1: QA_STORE_BINDING_V3,
    QA_STORE_BINDING_V2: QA_STORE_BINDING_V3,
    "078c52039c0eea66ebba21e977a5bc7be48a15c17da959125fdc86e517ae891d": (
        "c6f861f00aaac0da1d47e755f461b6c6a07912bfaacff3c013e60948b37474c4"
    ),
}


def optimized_store_files(files):
    scripts = [v for k, v in files.items() if Path(k).name == "recovery_store.py"]
    codecs = [v for k, v in files.items() if Path(k).name == "checkpoint_codec.py"]
    return len(scripts) == len(codecs) == 1 and (
        hashlib.sha256(scripts[0].encode()).hexdigest() == OPTIMIZED_SCRIPT_SHA
        and hashlib.sha256(codecs[0].encode()).hexdigest()
        in {LEGACY_OPTIMIZED_CODEC_SHA, XZ_V2_CODEC_SHA, OPTIMIZED_CODEC_SHA, ORIGIN_CODEC_SHA}
    )


def store_binding_matches(row, code, approved):
    actual = binding_digest(row, code)
    if actual == approved or actual in {
        APPROVED_STORE_UPGRADES.get(approved),
        ORIGIN_STORE_UPGRADES.get(approved),
    }:
        return True
    files = dict(code["current"]["files"])
    if any(
        Path(n).name == "checkpoint_codec.py"
        and hashlib.sha256(body.encode()).hexdigest() == ORIGIN_CODEC_SHA
        for n, body in files.items()
    ):
        return False
    changed = False
    if optimized_store_files(files):
        for name, body in list(files.items()):
            if Path(name).name == "checkpoint_codec.py":
                del files[name]
            if Path(name).name == "recovery_store.py":
                start = body.index("# CHECKPOINT_DELTA_DISPATCH_BEGIN\n")
                end = body.index("def main():", start)
                legacy = body[:start] + body[end:]
                if hashlib.sha256(legacy.encode()).hexdigest() != (
                    "914619ee256fba0cf87aa6f61c5635173b0db12cedb10d10d49804c072ddb7be"
                ):
                    raise PolicyError("Incremental store compatibility differs")
                files[name] = legacy
        if binding_digest(row, {"current": {"files": files}}) == approved:
            return True
    for name, body in files.items():
        if Path(name).name != "recovery_store.py" or hashlib.sha256(body.encode()).hexdigest() != (
            "914619ee256fba0cf87aa6f61c5635173b0db12cedb10d10d49804c072ddb7be"
        ):
            continue
        legacy = body.replace(STORE_RETENTION_PATCH, "", 1)
        if hashlib.sha256(legacy.encode()).hexdigest() != (
            "b05eae085bb66f9ba3dbe439330b45c9431ca93d83e6c4b7b337dedca41b4638"
        ):
            raise PolicyError("Reviewed checkpoint retention compatibility differs")
        files[name] = legacy
        changed = True
    return changed and binding_digest(row, {"current": {"files": files}}) == approved


class ExternalRecoveryRequired(PolicyError):
    """A previous attempt has no adopted journal/receipt."""


def intended_execution(config):
    return {
        **config,
        "execution_enabled": True,
        "broker_enabled": False if config.get("investigation") else True,
    }


def recovery_profiles(*configs):
    return {
        config_digest(profile): profile
        for config in configs
        for profile in (config, intended_execution(config))
    }


def resolve_recovery_profile(config, admitted_digest, profiles=None, *, origin=None):
    from .epic_templates import Registry

    if origin is not None and not isinstance(profiles, Registry):
        raise PolicyError("Derived recovery needs its installed template registry")
    if profiles is None:
        profile = config
    elif isinstance(profiles, Registry):
        profile = profiles.resolve(admitted_digest, origin=origin)
    else:
        profile = profiles.get(admitted_digest)
    if profile is not None and profile.get("epic_origin") and not isinstance(profiles, Registry):
        raise PolicyError("Derived recovery needs its installed template registry")
    if profile is None or config_digest(profile) != admitted_digest:
        raise PolicyError("Recovery admission has a different frozen configuration")
    scope = (
        "server",
        "project_id",
        "recovery_store",
        "repository",
        "repository_id",
        "github_connection_id",
        "broker_transport",
        "broker_reads",
        "broker_allow_paused_triggers",
        "broker_compress_requests",
    )
    if any(profile.get(key) != config.get(key) for key in scope):
        raise PolicyError("Frozen recovery profile has a different controller or broker scope")
    if profile.get("base_branch") != config.get("base_branch"):
        from .epic_profile import recovery_base_compatible

        template_scope = False
        if (
            isinstance(profiles, Registry)
            and profile.get("epic_origin")
            and config.get("epic_origin")
        ):
            anchor = profiles.resolve(config_digest(config), origin=config["epic_origin"])
            if anchor != config:
                raise PolicyError("Recovery scope anchor is not an installed template profile")
            from .epic_profile import configured

            template_scope = (
                configured(profile)["final_branch"] == configured(anchor)["final_branch"]
            )
        if profiles is None or not (template_scope or recovery_base_compatible(profile, config)):
            raise PolicyError("Frozen recovery profile has a different base scope")
    return profile


def recovery_owner(config, identity):
    owner = (config.get("recovery_store") or {}).get("owner")
    if not owner or identity.get("automation_id") != owner:
        raise PolicyError("Recovery owner differs from the cloud controller")
    return owner


def checkpoint_origin_profile(config, checkpoint_data, profiles=None):
    _, value = checkpoint_data
    admitted_digest = value.get("config_digest")
    if not isinstance(admitted_digest, str) or value.get("schema_version") not in {
        "checkpoint/v1",
        "checkpoint/v2",
    }:
        raise PolicyError("Invalid recovery checkpoint configuration")
    from .checkpoint_codec import metadata_checked

    if value["schema_version"] == "checkpoint/v2":
        try:
            metadata_checked({k: v for k, v in value.items() if k not in {"journal", "artifacts"}})
        except (ValueError, KeyError, TypeError) as exc:
            raise PolicyError("Invalid versioned checkpoint metadata") from exc
    elif value.get("epic_origins") or value.get("epic_origin"):
        raise PolicyError("Derived origins require a versioned checkpoint")
    profile = resolve_recovery_profile(
        config, admitted_digest, profiles, origin=value.get("epic_origin")
    )
    if profile.get("epic_origin") != value.get("epic_origin"):
        raise PolicyError("Checkpoint is missing its derived profile origin")
    recovery_owner(profile, value["identity"])
    return profile


def root_profile(config, journal, root, profiles):
    from .epic_templates import Registry

    run = journal.get(root)
    origin = None
    if isinstance(profiles, Registry):
        origin = profiles.for_run(journal, root).get("epic_origin")
    profile = resolve_recovery_profile(config, run["config_digest"], profiles, origin=origin)
    if run["repository"] != profile["repository"]:
        raise PolicyError("Recovery admission repository differs from its frozen configuration")
    return profile


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def mac(value, key):
    return hmac.new(key.encode(), canonical(value), hashlib.sha256).hexdigest()


def unpack(data):
    if len(data) > MAX_COMPRESSED:
        raise PolicyError("Recovery checkpoint exceeds the compressed bound")
    from .checkpoint_codec import unpack as decode

    try:
        return decode(data)
    except (ValueError, EOFError) as exc:
        raise PolicyError("Recovery checkpoint is oversized or incomplete") from exc


class Checkpoints:
    def __init__(
        self,
        config,
        http,
        key,
        *,
        namespace="delivery",
        clock=time.monotonic,
        pause=time.sleep,
        cache_dir=None,
    ):
        self.config, self.http, self.key = config, http, key
        if namespace not in {"delivery", "diagnostic", "service"}:
            raise PolicyError("Unknown recovery namespace")
        self.namespace = namespace
        self.binding = config.get("recovery_store")
        if not self.binding or not key:
            raise PolicyError("Independent checkpoint store must be bound before cloud delivery")
        self.path = "/api/automations/" + self.binding["automation_id"]
        self.clock, self.pause = clock, pause
        self.checked = False
        self.optimized = False
        self.remote_index = None
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.metrics = {"rpc_calls": 0, "full_bytes": 0, "transferred_bytes": 0}

    def scope(self):
        if self.checked:
            return
        row, _ = self.http.request("GET", self.path)
        code, _ = self.http.request("GET", self.path + "/code")
        target = row["target"]
        scope_files = [
            n
            for n in code["current"]["files"]
            if n == "recovery_scope.json" or n.endswith("/recovery_scope.json")
        ]
        if len(scope_files) != 1:
            raise PolicyError("Recovery store needs one unambiguous owner scope file")
        if (
            not store_binding_matches(row, code, self.binding["approved_digest"])
            or row["project_id"] != self.config["project_id"]
            or row["status"] != "paused"
            or target.get("kind") != "script"
            or target.get("secrets") != ["project/PIPELINE_CONTROL_KEY"]
            or any(target.get(k) for k in ("repositories", "mcp_servers", "variables"))
            or json.loads(code["current"]["files"][scope_files[0]])
            != {"owner": self.binding["owner"]}
        ):
            raise PolicyError("Recovery store scope/code differs from its binding")
        self.checked = True
        self.optimized = optimized_store_files(code["current"]["files"])
        self.high_compression = self.optimized and any(
            Path(n).name == "checkpoint_codec.py"
            and hashlib.sha256(body.encode()).hexdigest() in {OPTIMIZED_CODEC_SHA, ORIGIN_CODEC_SHA}
            for n, body in code["current"]["files"].items()
        )
        self.origin_metadata = self.optimized and any(
            Path(n).name == "checkpoint_codec.py"
            and hashlib.sha256(body.encode()).hexdigest() == ORIGIN_CODEC_SHA
            for n, body in code["current"]["files"].items()
        )

    def call(self, action, **fields):
        self.scope()
        self.metrics["rpc_calls"] += 1
        event = {
            "action": action,
            "owner": self.binding["owner"],
            "namespace": self.namespace,
            "request_id": uuid4().hex,
            **fields,
        }
        body = {**event, "mac": mac(event, self.key)}
        from .transport import RemoteError

        item_id = None
        try:
            started, _ = self.http.request("POST", self.path + "/run", {"data": body})
            run = (started.get("run") or {}).get("id")
            item_id = (started.get("item") or {}).get("id")
        except RemoteError as exc:
            if not exc.unknown_outcome:
                raise
            run = None
        deadline = self.clock() + 120
        while self.clock() < deadline:
            if not run:
                history, _ = self.http.request("GET", self.path + "/runs?limit=100")
                if item_id:
                    matches = [r for r in history["runs"] if r.get("item_id") == item_id]
                    if len(matches) > 1:
                        raise PolicyError("Checkpoint queue identity is ambiguous")
                    run = matches[0]["id"] if matches else None
                else:
                    for summary in history["runs"]:
                        detail, _ = self.http.request("GET", self.path + "/runs/" + summary["id"])
                        if detail.get("item", {}).get("event", {}).get("data") == body:
                            run = detail["id"]
                            break
            if run:
                detail, _ = self.http.request("GET", self.path + "/runs/" + run)
                if item_id and detail.get("item_id") != item_id:
                    raise PolicyError("Checkpoint run differs from its queued item")
                if detail["status"] not in {"queued", "waiting", "running"}:
                    if detail["status"] != "succeeded" or detail.get("output_cut") is not False:
                        raise PolicyError(
                            "Independent checkpoint call failed; external effect refused"
                        )
                    result = json.loads(detail["output_tail"])
                    signature = result.pop("mac", "")
                    if (
                        not hmac.compare_digest(mac(result, self.key), str(signature))
                        or result.get("request_id") != event["request_id"]
                        or result.get("owner") != self.binding["owner"]
                        or result.get("namespace") != self.namespace
                    ):
                        raise PolicyError("Checkpoint response authentication differs")
                    if result.get("refused"):
                        raise PolicyError("Checkpoint refused: " + str(result["refused"]))
                    if self.optimized and result.get("index") and result.get("head"):
                        from . import checkpoint_codec as codec

                        self.remote_index = {
                            "checkpoint": result["head"]["checkpoint"],
                            "value": codec.unpack(base64.b64decode(result["index"], validate=True)),
                        }
                    return result
            self.pause(1)
        raise PolicyError(
            f"Checkpoint acknowledgement unknown (action={action}, item={item_id}, run={run}); "
            "external effect refused"
        )

    def head(self):
        return self.call("head")["head"]

    def put(self, value, parent):
        if hasattr(self, "scope"):
            self.scope()
        if value.get("schema_version") == "checkpoint/v2" and not getattr(
            self, "origin_metadata", False
        ):
            raise PolicyError("Derived checkpoint requires the reviewed origin-capable store codec")
        raw = canonical(value)
        if len(raw) > MAX_RAW:
            raise PolicyError("Recovery state exceeds the uncompressed checkpoint bound")
        from .checkpoint_codec import pack

        data = pack(value, legacy=not getattr(self, "high_compression", False))
        if len(data) > MAX_COMPRESSED:
            raise PolicyError("Recovery state exceeds the compressed checkpoint bound")
        identity = hashlib.sha256(data).hexdigest()
        if getattr(self, "optimized", False) and value.get("schema_version") in {
            "checkpoint/v1",
            "checkpoint/v2",
        }:
            from . import checkpoint_codec as codec

            known = self.remote_index
            if parent is not None and (not known or known["checkpoint"] != parent):
                actual = self.head()
                if not actual or actual["checkpoint"] != parent:
                    raise PolicyError("Checkpoint parent changed before transfer")
                known = self.remote_index
            if identity == parent and known and known["checkpoint"] == parent:
                self.metrics["duplicate_skips"] = self.metrics.get("duplicate_skips", 0) + 1
                return identity
            change = codec.delta(
                value, known["value"] if known and known["checkpoint"] == parent else None
            )
            transfer = codec.pack(change, legacy=not getattr(self, "high_compression", False))
            self.metrics["full_bytes"] += len(data)
            self.metrics["transferred_bytes"] += len(transfer)
            fields = {
                "checkpoint": identity,
                "parent": parent,
                "full_size": len(data),
                "size": len(transfer),
                "transfer_digest": codec.sha(transfer),
            }
            try:
                if len(transfer) <= CHUNK:
                    result = self.call("apply", **fields, data=base64.b64encode(transfer).decode())
                else:
                    result = self.call("delta_begin", **fields)
                    if not result.get("committed"):
                        for n in range((len(transfer) + CHUNK - 1) // CHUNK):
                            self.call(
                                "delta_chunk",
                                checkpoint=identity,
                                parent=parent,
                                index=n,
                                data=base64.b64encode(
                                    transfer[n * CHUNK : (n + 1) * CHUNK]
                                ).decode(),
                            )
                        result = self.call("delta_finish", checkpoint=identity, parent=parent)
                if not result.get("committed") or result["head"]["checkpoint"] != identity:
                    raise PolicyError("Incremental checkpoint was not adopted")
                return identity
            except PolicyError as exc:
                if str(exc) != "Checkpoint refused: state_budget_exceeded":
                    raise
                self.metrics["full_fallbacks"] = self.metrics.get("full_fallbacks", 0) + 1
        result = self.call("begin", checkpoint=identity, parent=parent, size=len(data))
        if not result.get("committed"):
            for index in range((len(data) + CHUNK - 1) // CHUNK):
                self.call(
                    "chunk",
                    checkpoint=identity,
                    index=index,
                    data=base64.b64encode(data[index * CHUNK : (index + 1) * CHUNK]).decode(),
                )
            result = self.call("finish", checkpoint=identity)
        if not result.get("committed") or result["head"]["checkpoint"] != identity:
            raise PolicyError("Independent checkpoint was not adopted")
        return identity

    def get(self):
        head = self.head()
        if not head:
            raise PolicyError("No independent recovery checkpoint")
        if type(head["size"]) is not int or not 0 < head["size"] <= MAX_COMPRESSED:
            raise PolicyError("Invalid recovery size")
        if (
            getattr(self, "optimized", False)
            and self.remote_index
            and (self.remote_index["checkpoint"] == head["checkpoint"])
        ):
            return self._get_delta(head)
        data = b"".join(
            base64.b64decode(
                self.call("read", checkpoint=head["checkpoint"], index=index)["data"], validate=True
            )
            for index in range((head["size"] + CHUNK - 1) // CHUNK)
        )
        if len(data) != head["size"] or hashlib.sha256(data).hexdigest() != head["checkpoint"]:
            raise PolicyError("Checkpoint download digest differs")
        return head["checkpoint"], unpack(data)

    def _get_delta(self, head):
        from . import checkpoint_codec as codec
        from .artifacts import Artifacts

        base = {"schema_version": "checkpoint/v1", "journal": "", "artifacts": {}}
        if self.cache_dir is not None:
            path = self.cache_dir / "journal.sqlite3"
            if path.is_file():
                with tempfile.TemporaryDirectory() as folder:
                    source = sqlite3.connect(path)
                    backup = sqlite3.connect(Path(folder) / "copy.sqlite3")
                    try:
                        source.backup(backup)
                    finally:
                        backup.close()
                        source.close()
                    base["journal"] = base64.b64encode(
                        (Path(folder) / "copy.sqlite3").read_bytes()
                    ).decode()
            artifacts = Artifacts(self.cache_dir / "artifacts")
            for path in artifacts.directory.glob("*.json"):
                base["artifacts"][path.stem] = artifacts.get(path.stem)
        known = codec.index(base)
        if len(codec.canonical(known)) > CHUNK:
            base = {"schema_version": "checkpoint/v1", "journal": "", "artifacts": {}}
            known = codec.index(base)
        first = self.call("read_delta", checkpoint=head["checkpoint"], known=known, index=0)
        size = first["size"]
        if type(size) is not int or not 0 < size <= MAX_COMPRESSED:
            raise PolicyError("Invalid delta download size")
        parts = [first]
        for n in range(1, (size + CHUNK - 1) // CHUNK):
            parts.append(
                self.call("read_delta", checkpoint=head["checkpoint"], known=known, index=n)
            )
        if any(
            p["head"] != head
            or p["size"] != size
            or p["transfer_digest"] != first["transfer_digest"]
            for p in parts
        ):
            raise PolicyError("Delta download changed while reading")
        data = b"".join(base64.b64decode(p["data"], validate=True) for p in parts)
        if len(data) != size or codec.sha(data) != first["transfer_digest"]:
            raise PolicyError("Delta download digest differs")
        value = codec.apply(base, codec.unpack(data))
        full = codec.pack(value)
        if len(full) != head["size"] or codec.sha(full) != head["checkpoint"]:
            full = codec.pack(value, legacy=True)
            if len(full) != head["size"] or codec.sha(full) != head["checkpoint"]:
                raise PolicyError("Reconstructed recovery checkpoint differs")
        self.metrics["transferred_bytes"] += size
        self.metrics["full_bytes"] += len(full)
        return head["checkpoint"], value


class WriteAhead:
    def __init__(self, config, journal, artifacts, checkpoints, identity, *, profiles=None):
        recovery_owner(config, identity)
        if "aggregate_admission" in config:
            journal.aggregate_policy_required = True
        self.config, self.journal = config, journal
        self.profiles = profiles
        self.artifacts, self.checkpoints, self.identity = Path(artifacts), checkpoints, identity
        head = checkpoints.head()
        self.parent = head["checkpoint"] if head else None
        self.local_head = self.artifacts.parent / "checkpoint-head.json"
        local = json.loads(self.local_head.read_text()) if self.local_head.exists() else None
        if local != self.parent:
            checkpoint_data = None
            origin = config
            if profiles is not None and head:
                checkpoint_data = checkpoints.get()
                origin = checkpoint_origin_profile(config, checkpoint_data, profiles)
            adopted = adopt_pending_head(
                origin,
                journal,
                self.artifacts,
                checkpoints,
                checkpoint_data=checkpoint_data,
                profiles=profiles,
            )
            if not adopted:
                raise PolicyError(
                    "Independent checkpoint advanced; reconcile before another effect"
                )

    def save(self, operation):
        from .epic_templates import Registry, journal_origins

        if journal_origins(self.journal) and not isinstance(self.profiles, Registry):
            raise PolicyError("Checkpointing a derived graph needs its installed template registry")
        profile = root_profile(self.config, self.journal, operation["run_id"], self.profiles)
        if profile.get("epic_origin"):
            row = self.journal.connection.execute(
                "SELECT document FROM epics WHERE run_id=?", (profile["epic_origin"]["root_id"],)
            ).fetchone()
            if row and "target_revision" in json.loads(row[0]):
                from .target_state import validated

                validated(
                    profile,
                    self.journal,
                    profile["epic_origin"]["root_id"],
                    json.loads(row[0]),
                    getattr(self.checkpoints, "key", None),
                )
        if self.journal.connection.in_transaction:
            raise PolicyError("Checkpoint cannot capture an open journal transaction")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite3"
            backup = sqlite3.connect(path)
            self.journal.connection.backup(backup)
            pages = backup.execute("PRAGMA page_count").fetchone()[0]
            free = backup.execute("PRAGMA freelist_count").fetchone()[0]
            if free > max(32, pages // 8):
                backup.execute("VACUUM")
            backup.close()
            data = base64.b64encode(path.read_bytes()).decode()
        artifacts = {}
        if self.artifacts.exists():
            from .artifacts import Artifacts

            store = Artifacts(self.artifacts)
            for path in self.artifacts.iterdir():
                if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name) or path.is_symlink():
                    raise PolicyError("Unexpected recovery artifact path")
                artifacts[path.stem] = store.get(path.stem)
        value = {
            "schema_version": "checkpoint/v1",
            "identity": self.identity,
            "config_digest": config_digest(profile),
            "operation": operation,
            "journal": data,
            "artifacts": artifacts,
        }
        if isinstance(self.profiles, Registry):
            origins = self.profiles.validate_journal(self.journal)
            if origins:
                value["schema_version"] = "checkpoint/v2"
                value["epic_origins"] = origins
                value["epic_origin"] = profile.get("epic_origin")
        from .checkpoint_codec import pack

        expected = hashlib.sha256(
            pack(value, legacy=not getattr(self.checkpoints, "high_compression", False))
        ).hexdigest()
        pending = {
            "checkpoint": expected,
            "parent": self.parent,
            "identity": self.identity,
            "config_digest": config_digest(profile),
            "operation_digest": digest(operation),
        }
        pending_path = self.artifacts.parent / "checkpoint-pending.json"
        pending_tmp = pending_path.with_suffix(".tmp")
        pending_tmp.write_bytes(canonical(pending))
        pending_tmp.replace(pending_path)
        self.parent = self.checkpoints.put(value, self.parent)
        temporary = self.local_head.with_suffix(".tmp")
        temporary.write_bytes(canonical(self.parent))
        temporary.replace(self.local_head)
        pending_path.unlink(missing_ok=True)
        self.journal.durable_checkpoint = {
            "operation": json.loads(json.dumps(operation)),
            "identity": dict(self.identity),
            "checkpoint": self.parent,
        }
        return self.parent


def adopt_pending_head(
    config, journal, artifacts, checkpoints, *, checkpoint_data=None, profiles=None
):
    state = Path(artifacts).parent
    pending_path = state / "checkpoint-pending.json"
    if not pending_path.exists():
        return False
    pending = json.loads(pending_path.read_text())
    local_path = state / "checkpoint-head.json"
    local = json.loads(local_path.read_text()) if local_path.exists() else None
    already_adopted = local == pending["checkpoint"]
    if (not already_adopted and local != pending["parent"]) or pending[
        "config_digest"
    ] != config_digest(config):
        return False
    head = checkpoints.head()
    if (
        not head
        or head["checkpoint"] != pending["checkpoint"]
        or head["parent"] != pending["parent"]
    ):
        return False
    checkpoint, value = checkpoint_data if checkpoint_data is not None else checkpoints.get()
    if (
        checkpoint != pending["checkpoint"]
        or value["identity"] != pending["identity"]
        or value["identity"]["automation_id"] != config["recovery_store"]["owner"]
        or value["config_digest"] != config_digest(config)
        or digest(value["operation"]) != pending["operation_digest"]
    ):
        return False
    operation = value["operation"]
    from .epic_templates import Registry, journal_origins

    if isinstance(profiles, Registry):
        profiles.validate_checkpoint(journal, value, control_key=getattr(checkpoints, "key", None))
    elif value.get("epic_origins") or journal_origins(journal):
        raise PolicyError("Checkpoint adoption needs its installed template registry")
    root_profile(config, journal, operation["run_id"], profiles)
    marker = {
        "checkpoint": checkpoint,
        "origin": pending["identity"],
        "external_effect_started": False,
    }
    if already_adopted:
        pending_path.unlink()
        return True
    if not journal.effect_not_started(operation):
        if operation["kind"] != "tick":
            return False
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "snapshot.sqlite3"
            path.write_bytes(base64.b64decode(value["journal"], validate=True))
            saved = sqlite3.connect(path)
            saved.row_factory = sqlite3.Row
            try:
                native_sequence = saved.execute(
                    "SELECT COALESCE(MAX(sequence),0) FROM events"
                ).fetchone()[0]
                for row in saved.execute("SELECT * FROM runs"):
                    if dict(row) != journal.get(row["id"]):
                        return False
                    events = saved.execute(
                        "SELECT * FROM events WHERE run_id=? ORDER BY sequence", (row["id"],)
                    ).fetchall()
                    current = journal.connection.execute(
                        "SELECT * FROM events WHERE run_id=? ORDER BY sequence", (row["id"],)
                    ).fetchall()
                    if (
                        row["id"] == operation["run_id"]
                        and current
                        and current[-1]["sequence"] > native_sequence
                        and current[-1]["kind"] == "checkpoint_ack_reconciled"
                        and digest(json.loads(current[-1]["data"])) == digest(marker)
                    ):
                        current = current[:-1]
                    if [dict(e) for e in events] != [dict(e) for e in current]:
                        return False
                if saved.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone():
                    for row in saved.execute("SELECT * FROM deliveries"):
                        current = journal.connection.execute(
                            "SELECT * FROM deliveries WHERE run_id=?", (row["run_id"],)
                        ).fetchone()
                        if current is None or dict(row) != dict(current):
                            return False
            finally:
                saved.close()
    if not any(
        e["kind"] == "checkpoint_ack_reconciled" and digest(e["data"]) == digest(marker)
        for e in journal.events(operation["run_id"])
    ):
        journal.record(operation["run_id"], "checkpoint_ack_reconciled", marker)
    temporary = local_path.with_suffix(".tmp")
    temporary.write_bytes(canonical(checkpoint))
    temporary.replace(local_path)
    pending_path.unlink()
    return True


def session_name(intent):
    if not re.fullmatch(r"[a-f0-9-]{36}", intent):
        raise PolicyError("Invalid launch intent")
    return "pipeline-" + intent.replace("-", "")


def reconcile_workers(config, journal, http, *, run_ids=None, profiles=None):
    from .domain import Selection
    from .platform import Collegium, WorkerBinding, agent_digest

    pending = journal.connection.execute(
        "SELECT id FROM runs WHERE pending_intent IS NOT NULL"
    ).fetchall()
    selected = [root for (root,) in pending if run_ids is None or root in run_ids]
    frozen = {root: root_profile(config, journal, root, profiles) for root in selected}
    sessions_by_project = {}
    recovered = []
    for root in selected:
        run = journal.get(root)
        events = journal.events(run["id"])
        intent = run["pending_intent"]
        launch = [e for e in events if e["kind"] == "launched" and e["data"]["intent"] == intent]
        if launch:
            continue
        dispatch = [
            e["data"]
            for e in events
            if e["kind"] == "dispatch_intent" and e["data"]["intent"] == intent
        ]
        if len(dispatch) != 1:
            raise PolicyError("Recovery launch intent is ambiguous")
        selection = Selection(**dispatch[0]["selection"])
        profile = frozen[root]
        rows = [b for b in profile["workers"].values() if b["selection"] == asdict(selection)]
        if len(rows) != 1:
            raise PolicyError("Recovery worker binding is ambiguous")
        binding = WorkerBinding(**{**rows[0], "selection": selection})
        agent, _ = http.request("GET", "/api/agents/" + binding.agent_id)
        if agent_digest(agent) != binding.approved_agent_digest:
            raise PolicyError("Recovery worker configuration changed")
        requests = [
            e["data"]
            for e in events
            if e["kind"] == "dispatch_request" and e["data"]["intent"] == intent
        ]
        if len(requests) != 1 or digest(requests[0]["request"]) != dispatch[0]["request_digest"]:
            raise PolicyError("Original recovery request is missing or changed")
        request = requests[0]["request"]
        if (
            request["binding"] != asdict(binding)
            or request["config"] != run["config_digest"]
            or request["acceptance"] != run["task"]
        ):
            raise PolicyError("Original recovery request scope differs")
        if request.get("continuation") is not None:
            from scripts.aggregate.continuation_receipts import recover

            recovered.append(recover(journal, run["id"], request, http))
            continue
        if binding.project_id not in sessions_by_project:
            sessions, headers = http.request(
                "GET", "/session?project_id=" + binding.project_id + "&foreign=none"
            )
            if headers.get("x-next-after") or not isinstance(sessions, list):
                raise PolicyError("Incomplete recovery session listing")
            sessions_by_project[binding.project_id] = sessions
        sessions = sessions_by_project[binding.project_id]
        found = [
            s
            for s in sessions
            if s.get("name") == session_name(intent) and s.get("agent_id") == binding.agent_id
        ]
        if not found and journal.effect_not_started(
            {"kind": "session_create", "run_id": run["id"], "intent": intent}
        ):
            if run["state"] == "reconciling":
                with journal.transaction():
                    journal.connection.execute(
                        "UPDATE runs SET state=?,version=version+1 WHERE id=?",
                        (requests[0]["stage"], run["id"]),
                    )
                    journal._event(
                        run["id"], "launch_reconciled", {"intent": intent, "not_started": True}
                    )
            recovered.append({"session_id": None, "turn_id": None, "not_started": True})
            continue
        if len(found) != 1:
            raise PolicyError("Named session absent or ambiguous; no replacement launched")
        session = found[0]
        if any(
            session.get(k) != v
            for k, v in {
                "project_id": binding.project_id,
                "runtime": binding.runtime,
                "harness": binding.harness,
                "environment_id": binding.environment_id,
            }.items()
        ):
            raise PolicyError("Recovery session identity differs")
        known = [
            e["data"]["session_id"]
            for e in events
            if e["kind"] == "session_created" and e["data"]["intent"] == intent
        ]
        if known and known != [session["id"]]:
            raise PolicyError("Recovery session differs from the journal")
        history, _ = http.request("GET", "/session/" + session["id"] + "/runtime_events/list")
        if (
            not isinstance(history, dict)
            or history.get("has_more") is not False
            or not isinstance(history.get("data"), list)
            or any(not isinstance(e, dict) for e in history["data"])
        ):
            raise PolicyError("Recovery runtime events are incomplete")
        prompt = request["prompt"]
        messages = [e for e in history["data"] if e.get("type") == "user.message"]
        if any(
            not isinstance(e.get("content"), list)
            or any(
                not isinstance(part, dict)
                or part.get("type") == "text"
                and not isinstance(part.get("text"), str)
                for part in e["content"]
            )
            or not isinstance(e.get("traceparent"), str)
            for e in messages
        ):
            raise PolicyError("Recovery prompt content or trace is incomplete")
        matching = [
            e
            for e in messages
            if "".join(p.get("text", "") for p in e.get("content", []) if p.get("type") == "text")
            == prompt
        ]
        if len(messages) > 1 or len(matching) != len(messages):
            raise PolicyError("Recovery prompt differs or is ambiguous")
        turn_id = None
        if matching:
            trace = matching[0].get("traceparent", "").split("-")
            if len(trace) != 4 or not re.fullmatch(r"[a-f0-9]{32}", trace[1]):
                raise PolicyError("Recovery prompt trace is absent")
            turns, _ = http.request("GET", "/api/agents/" + binding.agent_id + "/runs?limit=100")
            found_turns = [
                r
                for r in turns["runs"]
                if r.get("session_id") == session["id"] and r.get("trace_id") == trace[1]
            ]
            if len(found_turns) > 1:
                raise PolicyError("Recovery turn identity is ambiguous")
            if found_turns:
                turn_id = found_turns[0]["id"]
                turn = Collegium(http).observe(session["id"], turn_id)
                if (
                    turn.get("id") != turn_id
                    or turn.get("trace_id") != trace[1]
                    or turn.get("session_id") != session["id"]
                ):
                    raise PolicyError("Recovery turn trace differs")
        if run["state"] == "reconciling":
            with journal.transaction():
                journal.connection.execute(
                    "UPDATE runs SET state=?,version=version+1 WHERE id=?",
                    (requests[0]["stage"], run["id"]),
                )
                journal._event(run["id"], "launch_reconciled", {"intent": intent})
        if not known:
            journal.record_session(run["id"], intent, session["id"])
        if turn_id:
            journal.record_launch(run["id"], intent, session["id"], turn_id)
        prompt_operation = {"kind": "prompt", "run_id": run["id"], "intent": intent}
        prompt_effects = [
            e["kind"]
            for e in events
            if e["kind"] in {"effect_attempt", "effect_not_started"}
            and e["data"].get("operation") == prompt_operation
        ]
        prompt_not_started = not messages and prompt_effects == (
            ["effect_attempt", "effect_not_started"] * (len(prompt_effects) // 2)
        )
        recovered.append(
            {
                "session_id": session["id"],
                "turn_id": turn_id,
                **({"prompt_not_started": True} if prompt_not_started else {}),
            }
        )
    return recovered


def reconcile_broker(
    config, journal, github, operation, *, http=None, control_key=None, artifacts=None
):
    if operation.get("operation") == "jira_projection_transition":
        from scripts.aggregate.jira_projection import reconcile

        return reconcile(config, journal, operation, http=http)

    if operation.get("operation") in {"jira_export_create", "jira_export_link"}:
        from scripts.aggregate.jira_export import reconcile

        return reconcile(config, journal, operation, http=http)

    from .broker import PRBroker

    if operation.get("operation") == "epic_target_probe_close":
        from .target_probe_client import reconcile

        if http is None or control_key is None:
            raise PolicyError("Probe close recovery requires its explicit owner transport/key")
        return reconcile(config, journal, http, operation, control_key=control_key)

    if operation.get("operation") == "epic_target_revision":
        from .target_client import reconcile

        if http is None or control_key is None:
            raise PolicyError("Target revision recovery requires its explicit owner transport/key")
        return reconcile(config, journal, http, operation, control_key=control_key)

    if operation.get("operation") == "epic_integration":
        from .epic_integration import reconcile

        if http is None:
            raise PolicyError("Integration recovery needs explicit platform HTTP")
        return reconcile(
            config, journal, http, operation, control_key=control_key, artifacts=artifacts
        )

    if (
        config.get("epic_delivery")
        and journal.events(operation["run_id"])[0]["data"].get("purpose") == "epic"
    ):
        from .epic_profile import reconcile_publication

        return reconcile_publication(
            config,
            journal,
            github,
            operation,
            http=http,
            control_key=control_key,
            artifacts=artifacts,
        )
    from .recovery_clients import observation_client

    github = observation_client(
        config,
        journal,
        operation["run_id"],
        http=http,
        provided=github,
        control_key=control_key,
        artifacts=artifacts,
    )
    refused = github.observe_action(operation)
    if refused is not None:
        return refused
    broker = PRBroker(config, journal, github, observation_only=True)
    root, payload = operation["run_id"], operation["payload"]
    kind = operation["operation"]
    if kind == "branch":
        return {"branch": broker.branch(root, payload["sha"])}
    if kind == "commit":
        changes = {
            r["path"]: base64.b64decode(r["contents"], validate=True).decode()
            for r in payload["fileChanges"]["additions"]
        }
        changes.update({r["path"]: None for r in payload["fileChanges"]["deletions"]})
        return {
            "head": broker.commit(
                root,
                payload["branch"]["branchName"],
                payload["expectedHeadOid"],
                changes,
                int(operation["key"].split(":")[1]),
            )
        }
    row = journal.connection.execute(
        "SELECT document FROM deliveries WHERE run_id=?", (root,)
    ).fetchone()
    if not row:
        raise PolicyError("Recovery delivery document is missing")
    doc = json.loads(row[0])
    if kind == "pr":
        prefix = "<!-- collegium-run:" + root + " -->\n\n"
        if not payload["body"].startswith(prefix):
            raise PolicyError("Recovery PR body identity differs")
        return broker.open_pr(
            root,
            payload["head"],
            doc["head"],
            doc["base"],
            payload["title"],
            description=payload["body"][len(prefix) :],
        )
    if kind in {"draft", "ready"}:
        return broker.draft(
            root,
            doc["pr"]["number"],
            payload["pullRequestId"],
            draft=kind == "draft",
            cycle=int(operation["key"].split(":")[1]),
        )
    raise PolicyError("Unknown recovery broker action")


def validate_import_receipt(journal, receipt):
    if receipt.get("external_effects_reconciled") is False or "source_history_checked" in receipt:
        raise PolicyError("Migration custody does not reconcile external effects")
    if receipt.get("schema_version") == "aggregate-ancestor-reconciliation/v1":
        from .aggregate_recovery import validate_receipt

        return validate_receipt(journal, receipt)
    root = journal.get(receipt["root"])
    if root["config_digest"] != receipt["config_digest"] or not any(
        e["kind"] == "checkpoint_recovered" and e["data"]["checkpoint"] == receipt["checkpoint"]
        for e in journal.events(receipt["root"])
    ):
        raise PolicyError("Recovery receipt is detached from the imported journal")


def checkpoint_origin_checked(
    config,
    value,
    http,
    *,
    namespace="delivery",
    diagnostic=False,
    current_identity=None,
    migration=None,
    source_history=None,
):
    identity = value["identity"]
    owner = config["recovery_store"]["owner"]
    for key, prefix in (("automation_id", "aut"), ("run_id", "run"), ("attempt_id", "att")):
        if not re.fullmatch(prefix + r"_[A-Za-z0-9]+", identity.get(key, "")):
            raise PolicyError("Invalid recovery origin identity")
    prior, _ = http.request("GET", "/api/automations/" + owner + "/runs/" + identity["run_id"])
    data = prior.get("item", {}).get("event", {}).get("data") or {}
    allowed = data.get("action") == ("recovery-probe" if diagnostic else "deliver")
    if not diagnostic and namespace == "delivery":
        allowed = allowed or (
            data.get("action") == "mcp-pilot"
            and data.get("operation")
            in {
                "prepare",
                "start",
                "resume",
                "recover-candidate",
                "replan",
                "recover-input",
                "recover-checked-export",
                "status",
                "tick",
                "cancel",
                "drain",
            }
        )
        allowed = allowed or (
            data.get("action") == "shutdown-service"
            and data.get("mode") in {"start", "inspect"}
            and data.get("case") in {"ticket-cancel", "ticket-drain", "epic-cancel", "epic-drain"}
        )
        allowed = allowed or (
            data.get("action") == "epic"
            and data.get("operation")
            in {
                "prepare",
                "start",
                "start-jira",
                "resume",
                "import-jira",
                "import-decision",
                "cancel",
                "drain",
                "final-pr",
                "preview-final-target",
                "export-preview",
                "export-jira",
                "reconcile-jira",
                "tick",
                "pause",
            }
        )
        target_operation = value.get("operation") or {}
        allowed = allowed or (
            data.get("action") == "epic"
            and data.get("operation") == "refresh-final-target"
            and data.get("profile") == "epic-template"
            and set(data)
            == {
                "action",
                "operation",
                "profile",
                "run_id",
                "hold_digest",
                "source_head",
                "target_head",
            }
            and data["run_id"] == (value.get("epic_origin") or {}).get("root_id")
        )  # Registry below binds progress effects to the exact authenticated adoption.
        if target_operation.get("operation") == "epic_target_revision":
            from .target_authority import event as target_event

            allowed = allowed or (
                target_operation.get("kind") == "broker"
                and data
                == target_event(
                    target_operation["payload"], {"root_id": target_operation["run_id"]}
                )
            )
        allowed = allowed or (
            data.get("action") == "working-service"
            and data.get("mode") in {"run", "finalize"}
            and bool(config.get("service_test"))
        )
        allowed = allowed or (
            config.get("epic_service_test")
            and data.get("action")
            == (
                "working-epic-service"
                if config["epic_service_test"].get("working_paths")
                else "epic-service"
            )
            and data.get("mode")
            in {
                "run",
                "crash",
                "retire",
                "retry-output",
                "reconcile-merges",
                "retry-integration",
                "retry-dependencies",
                "retry-validation-scope",
                "final-pr",
            }
        )
    allowed = allowed or (
        not diagnostic
        and data.get("action") == "ticket"
        and data.get("operation")
        in {
            "prepare",
            "import-jira",
            "start",
            "start-jira",
            "pause",
            "resume",
            "cancel",
            "drain",
            "projection-apply",
            "projection-reconcile",
            "review-findings",
        }
    )
    allowed = allowed or (
        bool(config.get("investigation"))
        and data.get("action") == "investigate"
        and data.get("operation")
        in {
            "prepare",
            "status",
            "evidence",
            "decision-preview",
            "tick",
            "pause",
            "resume",
            "repair",
            "recovery-hold",
            "checkpoint-hold",
            "approve-decision",
        }
    )
    if namespace == "service":
        allowed = data in (
            {"action": "service-test", "mode": "run"},
            {"action": "service-test", "mode": "finalize"},
        )
    allowed = allowed or (
        (migration is not None or source_history is not None) and data.get("action") == "reconcile"
    )
    attempts = prior.get("attempts") or []
    from .automatic_recovery import current_attempt

    live_origin = bool(
        current_identity
        and current_identity["automation_id"] == owner
        and current_identity["run_id"] == identity["run_id"]
        and prior.get("status") == "running"
        and current_attempt(prior, current_identity, recovery=True)
        and identity["attempt_id"] in {a["id"] for a in attempts}
        and (
            migration is not None
            and data == migration["event"]
            or source_history is not None
            and data
            in (
                {"action": "reconcile"},
                {"action": "reconcile", "profile": "working"},
                {"action": "reconcile", "profile": "epic-integration"},
                {"action": "reconcile", "profile": "epic-execution"},
                {"action": "reconcile", "profile": "epic-native"},
                {"action": "reconcile", "profile": "epic-template"},
            )
            or data.get("action") == "ticket"
            and data.get("operation") == "review-findings"
            or data.get("action") in {"ticket", "mcp-pilot", "epic"}
            and (
                data.get("operation") in {"start", "start-jira", "projection-apply"}
                or data.get("action") == "epic"
                and data.get("operation") in {"resume", "refresh-final-target", "tick"}
            )
        )
        and prior.get("started_by", {}).get("kind") == "person"
        and prior.get("item", {}).get("source") == "manual"
    )
    if (
        prior.get("automation_id") != owner
        or prior.get("id") != identity["run_id"]
        or (
            prior.get("status") not in {"cancelled", "failed"}
            and not live_origin
            and not (
                (migration is not None or source_history is not None)
                and prior.get("status") == "succeeded"
            )
        )
        or not allowed
        or not attempts
        or identity["attempt_id"] not in {a["id"] for a in attempts}
        or attempts[0].get("n") != 1
        or len(attempts) > 2
    ):
        raise PolicyError("Checkpoint origin is not a closed recoverable first attempt")
    return prior, data, attempts, live_origin


def restore_checkpoint(
    config,
    state,
    checkpoints,
    http,
    github,
    *,
    diagnostic=False,
    checkpoint_data=None,
    profiles=None,
    current_identity=None,
    migration=None,
    source_history=None,
):
    from .artifacts import Artifacts
    from .store import Journal

    if migration is not None and source_history is not None:
        raise PolicyError("Recovery modes must be distinct")
    if (migration is not None or source_history is not None) and (
        diagnostic or getattr(checkpoints, "namespace", "delivery") != "delivery"
    ):
        raise PolicyError("Migration custody requires the delivery checkpoint namespace")
    if migration is not None:
        from scripts.aggregate.bindings import migration_import_checked
    state = Path(state)
    migration_proof = history_proof = None
    checkpoint, value = checkpoint_data if checkpoint_data is not None else checkpoints.get()
    config = checkpoint_origin_profile(config, (checkpoint, value), profiles)
    identity = value["identity"]
    owner = config["recovery_store"]["owner"]
    prior, data, attempts, live_origin = checkpoint_origin_checked(
        config,
        value,
        http,
        namespace=getattr(checkpoints, "namespace", "delivery"),
        diagnostic=diagnostic,
        current_identity=current_identity,
        migration=migration,
        source_history=source_history,
    )
    receipts = state / (
        "history-restored"
        if source_history is not None
        else "migration-restored"
        if migration is not None
        else "reconciled"
    )
    receipts.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt_path = receipts / (
        identity["run_id"] + ("-" + checkpoint if live_origin else "") + ".json"
    )
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_text())
        if receipt.get("checkpoint") != checkpoint:
            raise PolicyError("Recovery checkpoint changed after import")
        if not (state / "journal.sqlite3").is_file():
            raise PolicyError("Recovery receipt has no imported journal")
        restored = Journal(state / "journal.sqlite3")
        try:
            from .epic_templates import Registry

            if isinstance(profiles, Registry):
                profiles.validate_journal(restored)
            if migration is None:
                if source_history is None:
                    validate_import_receipt(restored, receipt)
                else:
                    from .aggregate_recovery import checked_snapshot

                    checked_snapshot(
                        restored,
                        http,
                        source_history,
                        checkpoint,
                        value,
                        profiles=profiles,
                        control_key=getattr(checkpoints, "key", None),
                        artifacts=state / "artifacts",
                    )
            else:
                migration_import_checked(
                    restored, http, migration, checkpoint, value, attempts, receipt
                )
        finally:
            restored.close()
        return {**receipt, "already_imported": True}
    fence_path = state / "cloud-fence.json"
    if fence_path.exists():
        fence = json.loads(fence_path.read_text())
        anchor, _ = http.request("GET", "/api/automations/" + owner + "/runs/" + fence["run_id"])
        if anchor["started_at"] >= prior["started_at"] and not live_origin:
            raise PolicyError("Adopted controller state is newer than the lost attempt")
    with tempfile.TemporaryDirectory(prefix="recovery-stage-", dir=state) as folder:
        folder = Path(folder)
        database = folder / "journal.sqlite3"
        database.write_bytes(base64.b64decode(value["journal"], validate=True))
        journal = Journal(database)
        try:
            if journal.connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise PolicyError("Recovered SQLite integrity check failed")
            from .epic_templates import Registry

            if migration is not None:
                migration_proof = migration_import_checked(
                    journal, http, migration, checkpoint, value, attempts
                )
            elif source_history is not None:
                from .aggregate_recovery import checked_snapshot

                history_proof = checked_snapshot(
                    journal,
                    http,
                    source_history,
                    checkpoint,
                    value,
                    profiles=profiles,
                    control_key=getattr(checkpoints, "key", None),
                    artifacts=folder / "artifacts",
                )
            origin_event = data
            if migration_proof or history_proof:
                from .aggregate_recovery import metadata_origin_event

                origin_event = metadata_origin_event(
                    value["operation"], data, journal=journal, custody=history_proof
                )
            if isinstance(profiles, Registry):
                profiles.validate_checkpoint(
                    journal,
                    value,
                    origin_event=origin_event,
                    control_key=getattr(checkpoints, "key", None),
                )
            elif value.get("epic_origins") or value.get("epic_origin"):
                raise PolicyError("Derived checkpoint needs its installed template registry")
            store = Artifacts(folder / "artifacts")
            for artifact, content in value["artifacts"].items():
                if store.put(content) != artifact:
                    raise PolicyError("Recovery artifact digest differs")
            operation = value["operation"]
            if operation["kind"] == "epic_context" and (
                not isinstance(profiles, Registry) or not config.get("epic_origin")
            ):
                raise PolicyError("Context checkpoint requires its trusted derived profile")
            root_profile(config, journal, operation["run_id"], profiles)
            if operation["kind"] not in {
                "broker",
                "session_create",
                "session_continue",
                "prompt",
                "tick",
                "jira_projection",
                "epic_context",
            }:
                raise PolicyError("Unknown checkpoint effect type")
            if migration is not None:
                workers, continuations, broker = [], [], None
            else:
                from .continuation_recovery import reconcile as reconcile_continuations

                continuations = reconcile_continuations(
                    config, journal, http, profiles=profiles, operation=operation
                )
                broker = None
                if profiles is None:
                    if any(
                        e["kind"] == "jira_http_prepost_refused"
                        for e in journal.events(operation["run_id"])
                    ):
                        from scripts.aggregate.jira_http import reconcile_refusals

                        reconcile_refusals(config, journal, http, operation["run_id"])
                    workers = reconcile_workers(config, journal, http)
                    if operation["kind"] == "broker":
                        broker = reconcile_broker(
                            config,
                            journal,
                            github,
                            operation,
                            http=http,
                            control_key=checkpoints.key,
                            artifacts=store,
                        )
                    elif operation["kind"] == "jira_projection":
                        from .jira_projection_apply import not_started, operation_checked, reconcile

                        operation_checked(journal, operation)
                        broker = (
                            {"kind": "jira_projection", "not_started": True}
                            if not_started(journal, operation)
                            else reconcile(journal, operation, config=config, http=http)
                        )
                else:
                    workers, brokers = _reconcile_effects(
                        config,
                        journal,
                        http,
                        github,
                        profiles,
                        checkpoint_operation=operation,
                        control_key=getattr(checkpoints, "key", None),
                        artifacts=store,
                    )
                    workers = workers or []
                    if operation["kind"] in {"broker", "jira_projection", "epic_context"}:
                        broker = brokers.get((operation["run_id"], operation["key"]))
            journal.record(
                value["operation"]["run_id"],
                "checkpoint_recovered",
                {
                    "checkpoint": checkpoint,
                    "origin": identity,
                },
            )
            journal.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            journal.close()
        target_artifacts = Artifacts(state / "artifacts")
        for path in (folder / "artifacts").glob("*.json"):
            if target_artifacts.put(json.loads(path.read_text())) != path.stem:
                raise PolicyError("Imported artifact digest differs")
        target = state / "journal.sqlite3"
        if target.exists():
            original = sqlite3.connect(target)
            backup = sqlite3.connect(state / "before-recovery.sqlite3")
            try:
                original.backup(backup)
            finally:
                backup.close()
                original.close()
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        database.replace(target)
        head_path = state / "checkpoint-head.json"
        temporary_head = head_path.with_suffix(".tmp")
        temporary_head.write_bytes(canonical(checkpoint))
        temporary_head.replace(head_path)
        receipt = {
            "automation_id": owner,
            "root": value["operation"]["run_id"],
            "config_digest": config_digest(config),
            "run_id": identity["run_id"],
            "attempt_ids": [a["id"] for a in attempts],
            "checkpoint": checkpoint,
            "workers": workers,
            "broker": broker,
            "continuations": continuations,
            "external_mutations": 0,
        }
        if history_proof is not None:
            receipt.update(source_history_checked=history_proof, external_effects_reconciled=False)
        if migration_proof is not None:
            receipt.update(migration_custody=migration_proof, external_effects_reconciled=False)
        temporary = receipt_path.with_suffix(".tmp")
        temporary.write_bytes(canonical(receipt))
        temporary.replace(receipt_path)
        return receipt


def _reconcile_effects(
    config,
    journal,
    http,
    github,
    profiles,
    *,
    checkpoint_operation=None,
    control_key=None,
    artifacts=None,
):
    from .epic_templates import Registry
    from .jira_projection_apply import pending as jira_pending
    from .jira_projection_apply import reconcile as reconcile_jira

    if isinstance(profiles, Registry):
        profiles.validate_journal(journal)
    from .namespace_client import pending as context_pending

    contexts = context_pending(journal)
    if (
        checkpoint_operation
        and checkpoint_operation["kind"] == "epic_context"
        and checkpoint_operation not in contexts
    ):
        contexts.append(checkpoint_operation)
    projections = jira_pending(journal)
    if (
        checkpoint_operation
        and checkpoint_operation["kind"] == "jira_projection"
        and checkpoint_operation not in projections
    ):
        projections.append(checkpoint_operation)
    pending = journal.connection.execute(
        "SELECT id FROM runs WHERE pending_intent IS NOT NULL"
    ).fetchall()
    unresolved = []
    for row in journal.connection.execute("SELECT id FROM runs").fetchall():
        events = journal.events(row[0])
        done = {e["data"]["key"] for e in events if e["kind"] == "broker_done"}
        for e in events:
            if e["kind"] == "effect_attempt" and e["data"]["operation"]["kind"] == "broker":
                operation = e["data"]["operation"]
                if operation["run_id"] != row[0]:
                    raise PolicyError("Broker recovery operation belongs to a different admission")
                if operation["key"] not in done and operation not in unresolved:
                    unresolved.append(operation)
    if (
        checkpoint_operation
        and checkpoint_operation["kind"] == "broker"
        and checkpoint_operation not in unresolved
    ):
        unresolved.append(checkpoint_operation)
    if not pending and not unresolved and not projections and not contexts:
        return None, {}
    roots = dict.fromkeys(
        [row[0] for row in pending] + [op["run_id"] for op in unresolved + projections + contexts]
    )
    admitted = {root: root_profile(config, journal, root, profiles) for root in roots}
    worker_groups = {}
    for (root,) in pending:
        worker_groups.setdefault(config_digest(admitted[root]), set()).add(root)
    workers = []
    for run_ids in worker_groups.values():
        profile = admitted[next(iter(run_ids))]
        workers.extend(
            reconcile_workers(
                profile,
                journal,
                http,
                run_ids=run_ids,
                **({"profiles": profiles} if isinstance(profiles, Registry) else {}),
            )
        )
    broker = {}
    for operation in contexts:
        from .namespace_client import reconcile as reconcile_context

        broker[(operation["run_id"], operation["key"])] = reconcile_context(
            admitted[operation["run_id"]],
            journal,
            http,
            operation,
            key=control_key,
            artifacts=artifacts,
        )
    for operation in unresolved:
        key = (operation["run_id"], operation["key"])
        if journal.effect_not_started(operation):
            broker[key] = {"key": operation["key"], "not_started": True}
        else:
            broker[key] = reconcile_broker(
                admitted[operation["run_id"]],
                journal,
                github,
                operation,
                http=http,
                control_key=control_key,
                artifacts=artifacts,
            )
    for operation in projections:
        from .jira_projection_apply import not_started, operation_checked

        operation_checked(journal, operation)
        key = (operation["run_id"], operation["key"])
        broker[key] = (
            {"kind": "jira_projection", "action_id": operation["key"], "not_started": True}
            if not_started(journal, operation)
            else reconcile_jira(journal, operation, config=admitted[operation["run_id"]], http=http)
        )
    return workers, broker


def reconcile_existing(
    config,
    journal,
    http,
    github,
    *,
    profiles=None,
    control_key=None,
    artifacts=None,
    broker_details=False,
):
    workers, broker = _reconcile_effects(
        config, journal, http, github, profiles, control_key=control_key, artifacts=artifacts
    )
    from .continuation_recovery import reconcile as reconcile_continuations

    continuations = reconcile_continuations(config, journal, http, profiles=profiles)
    if workers is None and not continuations:
        return None
    return {
        "mode": "adopted_journal",
        "workers": workers or [],
        "continuations": continuations,
        "broker": [
            {"root": root, "key": key, "evidence": result} for (root, key), result in broker.items()
        ]
        if broker_details
        else list(broker.values()),
        "external_mutations": 0,
    }
