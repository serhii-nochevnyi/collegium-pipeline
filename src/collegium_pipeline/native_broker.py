import base64
import hashlib
import json
import time
import zlib
from urllib.parse import quote

from .adapters import Github
from .broker import GithubApp
from .domain import PolicyError, digest
from .transport import RemoteError

MARKER = "COLLEGIUM_BROKER_RESPONSE="


def commit_digest(payload, allowed_paths=None):
    files = payload["fileChanges"]
    changes = {
        r["path"]: base64.b64decode(r["contents"], validate=True).decode()
        for r in files["additions"]
    }
    changes.update({r["path"]: None for r in files["deletions"]})
    if len(changes) != len(files["additions"]) + len(files["deletions"]):
        raise PolicyError("Recovery commit paths are ambiguous")
    if allowed_paths is not None:
        from .broker import changes_checked

        changes = changes_checked(changes, allowed_paths)
    return digest(changes)


def encode_request(request, *, compress=False):
    raw = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) <= 60_000:
        return request
    if not compress:
        raise PolicyError("Large broker RPC requires reviewed compression support")
    transfer = json.loads(raw)
    encoding = "zlib-base64"
    changes = (transfer.get("payload") or {}).get("fileChanges", {})
    if request["method"] == "GIT_COMMIT" and "additions" in changes:
        # Compress UTF-8 source before base64; compressing already-base64 source
        # loses enough redundancy to exceed the platform's 256 KB event limit.
        for row in changes["additions"]:
            content = base64.b64decode(row.pop("contents"), validate=True)
            row["text"] = content.decode("utf-8")
        encoding = "git-text-zlib-base64"
    raw = json.dumps(transfer, sort_keys=True, separators=(",", ":")).encode()
    wire = {
        "encoding": encoding,
        "request_digest": digest(request),
        "data": base64.b64encode(zlib.compress(raw, 9)).decode(),
    }
    if len(raw) > 2_000_000 or len(json.dumps({"data": wire}).encode()) > 250_000:
        raise PolicyError("Broker RPC exceeds the bounded managed-event size")
    return wire


def binding_digest(row, code):
    return digest(
        {
            "project_id": row["project_id"],
            "target": row["target"],
            "status": row["status"],
            "triggers": row["triggers"],
            "files": code["current"]["files"],
        }
    )


def binding_matches(row, code, config):
    approved = config["native_broker"]["approved_digest"]
    if binding_digest(row, code) == approved:
        return True
    from .broker_compatibility import approved as approved_protocol_upgrade

    if approved_protocol_upgrade(config, row, binding_digest(row, code)):
        return True
    if not config.get("pr_draft"):
        return False
    files = dict(code["current"]["files"])
    scripts = [p for p in files if p.endswith("/native_github_broker.py")]
    scopes = [p for p in files if p.endswith("/broker_scope.json")]
    if len(scripts) != 1 or len(scopes) != 1:
        return False
    script, scope = scripts[0], scopes[0]
    needle = '        draft = scope.get("pr_draft", False)\n'
    check = 'or payload.get("draft") is not draft:'
    if files[script].count(needle) != 1 or files[script].count(check) != 1:
        return False
    files[script] = (
        files[script].replace(needle, "").replace(check, 'or payload.get("draft") is not False:')
    )
    value = json.loads(files[scope])
    if value.pop("pr_draft", None) is not True:
        return False
    files[scope] = json.dumps(value, sort_keys=True)
    return binding_digest(row, {"current": {"files": files}}) == approved


class ScriptTransport:
    def __init__(
        self,
        config,
        http,
        journal,
        run_id,
        *,
        clock=time.monotonic,
        pause=time.sleep,
        control_key=False,
    ):
        self.config, self.http, self.journal, self.run_id = config, http, journal, run_id
        self.clock, self.pause = clock, pause
        self.control_key = control_key
        self.binding = config["native_broker"]
        self.path = "/api/automations/" + self.binding["automation_id"]

    def scope(self):
        from .namespace_client import namespace_policy, role_for_config

        role = role_for_config(self.config)
        row, _ = self.http.request("GET", self.path)
        code, _ = self.http.request("GET", self.path + "/code")
        if not binding_matches(row, code, self.config):
            raise PolicyError("Native broker configuration/code changed")
        expected = [
            {
                "type": "github_repository",
                "url": "https://github.com/" + self.config["repository"],
                "connection": self.config["github_connection_id"],
                "access": "contributor",
            }
        ]
        target = row["target"]
        if (
            row["project_id"] != self.config["project_id"]
            or row["status"] != "paused"
            or (row["triggers"] and not self.config.get("broker_allow_paused_triggers", False))
            or target.get("kind") != "script"
            or target.get("repositories") != expected
            or target.get("secrets", [])
            != (
                ["project/PIPELINE_CONTROL_KEY"]
                if self.control_key or role is not None or self.config.get("epic_service_test")
                else []
            )
            or any(target.get(k) for k in ("variables", "mcp_servers"))
        ):
            raise PolicyError("Native broker scope differs from its admitted project/repository")
        scope_files = [
            p
            for p in code["current"]["files"]
            if p == "broker_scope.json" or p.endswith("/broker_scope.json")
        ]
        if len(scope_files) != 1:
            raise PolicyError("Native broker needs one unambiguous pinned scope file")
        scope = json.loads(code["current"]["files"][scope_files[0]])
        expected_scope = {k: self.config[k] for k in ("repository", "base_branch", "allowed_paths")}
        if role is not None:
            expected_scope["base_branch"] = self.config["epic_delivery"]["final_branch"]
            namespace_files = [
                p
                for p in code["current"]["files"]
                if p == "namespace_scope.json" or p.endswith("/namespace_scope.json")
            ]
            if len(namespace_files) != 1 or json.loads(
                code["current"]["files"][namespace_files[0]]
            ) != namespace_policy(self.config, role):
                raise PolicyError("Native namespace broker role or ceiling differs")
        if self.config.get("pr_draft"):
            expected_scope["pr_draft"] = True
        if self.config.get("repair_pr_mode") == "draft":
            expected_scope["pr_mode_changes"] = True
        if scope != expected_scope:
            raise PolicyError("Native broker path/branch policy differs")
        # Connection kind is checked through the authoritative project connection list.
        connections, _ = self.http.request(
            "GET", "/api/projects/" + self.config["project_id"] + "/github-connections"
        )
        own = [
            c for c in connections["connections"] if c["id"] == self.config["github_connection_id"]
        ]
        if len(own) != 1 or own[0].get("kind") != "github_app":
            raise PolicyError("Native broker requires the project's GitHub App connection")
        self.approved_files_digest = digest(code["current"]["files"])
        if "aggregate_admission" in self.config:
            version = code["current"].get("version")
            if type(version) is not int or version < 1:
                raise PolicyError("Aggregate broker needs the actual helper code version")
            self.approved_code_ref = "v" + str(version)
        return {"kind": "github_app", "credential_location": "native_egress_proxy"}

    def request(self, method, path, payload=None, *, idempotent_context=False):
        from .namespace_client import idempotent_cache_request, role_for_config

        role = role_for_config(self.config)
        if role is not None and method != "GET" and method not in {"NS_CONTEXT", "NS_ACTION"}:
            raise PolicyError("Namespace repository writes require their explicit signed authority")
        if idempotent_context:
            idempotent_cache_request(self.config, method, path, payload)
        if method != "GET" and (
            self.config.get("execution_enabled") is not True
            or self.config.get("broker_enabled") is not True
        ):
            raise PolicyError("Native broker write authority is disabled")
        self.scope()
        request = {"method": method, "path": path, "payload": payload}
        if "aggregate_admission" in self.config:
            request = json.loads(json.dumps(request, allow_nan=False))
        if method != "GET" and self.config.get("epic_service_test"):
            from .epic_service import authorize_rpc

            request["authorization"] = authorize_rpc(
                self.config, self.journal, self.run_id, request
            )
        wire = encode_request(request, compress=self.config.get("broker_compress_requests", False))
        if "aggregate_admission" in self.config:
            wire = json.loads(json.dumps(wire, allow_nan=False))
        key = digest(request)
        # This opt-in is accepted only for the pinned helper's typed cache route.
        # Its own immutable-key protocol permits replay; GitHub writes never do.
        mutation = method != "GET" and not idempotent_context
        aggregate_write = mutation and "aggregate_admission" in self.config
        aggregate_cache = idempotent_context and "aggregate_admission" in self.config
        events = self.journal.events(self.run_id)
        prior = (
            [
                e["data"]
                for e in events
                if e["kind"] == "broker_rpc_started" and e["data"]["key"] == key
            ]
            if mutation
            else []
        )
        intents = (
            [e for e in events if e["kind"] == "broker_rpc_intent" and e["data"]["key"] == key]
            if mutation
            else []
        )
        queued = (
            [
                e["data"]
                for e in events
                if e["kind"] == "broker_rpc_queued" and e["data"]["key"] == key
            ]
            if mutation
            else []
        )
        approved_code_ref = (
            intents[-1]["data"].get("approved_code_ref")
            if aggregate_write and intents
            else getattr(self, "approved_code_ref", None)
        )
        if prior:
            remote_run = prior[-1]["remote_run"]
        elif queued:
            remote_run = self.assigned_run(queued[-1]["item_id"], mutation)
            self.journal.record(
                self.run_id,
                "broker_rpc_started",
                {
                    "key": key,
                    "remote_run": remote_run,
                    "mutation": mutation,
                    **(
                        {"causal_receipt": queued[-1].get("causal_receipt") is True}
                        if aggregate_write
                        else {}
                    ),
                },
            )
        else:
            if intents:
                raise PolicyError("Unresolved broker submission; never launch a replacement")
            if mutation:
                self.journal.record(
                    self.run_id,
                    "broker_rpc_intent",
                    {
                        "key": key,
                        **(
                            {"approved_code_ref": approved_code_ref, "wire_digest": digest(wire)}
                            if aggregate_write
                            else {}
                        ),
                    },
                )
            if aggregate_cache:
                context = getattr(self.journal, "aggregate_native_controller", None)
                if context is None:
                    raise PolicyError("Aggregate cache HTTP needs its verified controller")
                selected = context.before_context_http(self, request, wire)
                if selected != approved_code_ref:
                    raise PolicyError("Aggregate cache helper changed before its POST")
            if aggregate_write:
                context = getattr(self.journal, "aggregate_native_controller", None)
                try:
                    if context is None:
                        raise PolicyError("Aggregate broker HTTP needs its verified controller")
                    selected = context.before_broker_http(self, request, wire)
                    if selected != approved_code_ref:
                        raise PolicyError("Aggregate helper code changed before its POST")
                except Exception:
                    self.journal.record(
                        self.run_id,
                        "aggregate_broker_prepost_refused",
                        {"key": key, "remote_run_created": False},
                    )
                    raise
            try:
                started, _ = self.http.request("POST", self.path + "/run", {"data": wire})
            except RemoteError as exc:
                if mutation and exc.status == 413 and not exc.unknown_outcome:
                    self.journal.record(
                        self.run_id,
                        "broker_rpc_refused",
                        {"key": key, "status": 413, "remote_run_created": False},
                    )
                raise
            remote_run = (started.get("run") or {}).get("id")
            if not remote_run:
                item_id = (started.get("item") or {}).get("id")
                if not item_id:
                    raise RemoteError(
                        "Broker submission omitted its run ID", unknown_outcome=mutation
                    )
                self.journal.record(
                    self.run_id,
                    "broker_rpc_queued",
                    {
                        "key": key,
                        "item_id": item_id,
                        **({"causal_receipt": True} if aggregate_write else {}),
                    },
                )
                if aggregate_write:
                    self.journal.checkpoint({"kind": "tick", "run_id": self.run_id})
                remote_run = self.assigned_run(item_id, mutation)
            self.journal.record(
                self.run_id,
                "broker_rpc_started",
                {
                    "key": key,
                    "remote_run": remote_run,
                    "mutation": mutation,
                    **({"causal_receipt": True} if aggregate_write else {}),
                },
            )
            if aggregate_write:
                self.journal.checkpoint({"kind": "tick", "run_id": self.run_id})
        deadline = self.clock() + 180
        while self.clock() < deadline:
            row, _ = self.http.request("GET", self.path + "/runs/" + remote_run)
            if row["status"] in {"running", "queued", "waiting"}:
                self.pause(1)
                continue
            if row["status"] != "succeeded" or row.get("output_cut") is not False:
                raise RemoteError(
                    "Broker job failed or output is incomplete", unknown_outcome=mutation
                )
            if (aggregate_write or aggregate_cache) and (
                row.get("id") != remote_run
                or row.get("automation_id") != self.binding["automation_id"]
                or not isinstance(approved_code_ref, str)
                or row.get("code_ref") != approved_code_ref
                or digest((row.get("item") or {}).get("event", {}).get("data"))
                != (intents[-1]["data"].get("wire_digest") if intents else digest(wire))
            ):
                raise RemoteError(
                    "Aggregate broker producer identity differs", unknown_outcome=True
                )
            lines = [
                line[len(MARKER) :]
                for line in row.get("output_tail", "").splitlines()
                if line.startswith(MARKER)
            ]
            if len(lines) != 1:
                raise RemoteError("Broker response absent or ambiguous", unknown_outcome=mutation)
            result = json.loads(lines[0])
            if result.get("request_digest") != key or type(result.get("status")) is not int:
                raise RemoteError("Broker response identity differs", unknown_outcome=mutation)
            status = result["status"]
            if not 200 <= status < 300:
                raise RemoteError(
                    f"Native GitHub HTTP {status}",
                    status=status,
                    unknown_outcome=mutation and status >= 500,
                    detail=result.get("body"),
                )
            return result["body"], {}
        raise RemoteError(
            "Broker job deadline exceeded; retain its run ID", unknown_outcome=mutation
        )

    def assigned_run(self, item_id, mutation):
        until = self.clock() + 180
        while self.clock() < until:
            try:
                rows, _ = self.http.request("GET", self.path + "/runs?limit=100")
            except RemoteError as exc:
                raise RemoteError(
                    "Broker queue observation unavailable; retain receipt", unknown_outcome=mutation
                ) from exc
            matches = [r for r in rows["runs"] if r.get("item_id") == item_id]
            if len(matches) > 1:
                raise PolicyError("Native broker queued item has ambiguous runs")
            if matches:
                return matches[0]["id"]
            self.pause(1)
        raise RemoteError(
            "Broker item is still queued; retain its receipt", unknown_outcome=mutation
        )


def broker_scope(config):
    scope = {k: config[k] for k in ("repository", "base_branch", "allowed_paths")}
    if config.get("pr_draft"):
        scope["pr_draft"] = True
    if config.get("repair_pr_mode") == "draft":
        scope["pr_mode_changes"] = True
    return scope


def mutation_request(repository, operation, payload):
    prefix = "/repos/" + repository
    routes = {
        "commit": ("GIT_COMMIT", "/git/commit-on-branch"),
        "branch": ("POST", "/git/refs"),
        "pr": ("POST", "/pulls"),
    }
    if operation in {"draft", "ready"}:
        return {
            "method": "PR_MODE",
            "path": prefix + "/pull-mode",
            "payload": {**payload, "draft": operation == "draft"},
        }
    if operation not in routes:
        raise PolicyError("Unknown native broker operation")
    method, path = routes[operation]
    return {"method": method, "path": prefix + path, "payload": payload}


class NativeGithubApp(GithubApp):
    def __init__(self, config, http, journal, run_id, *, namespace_authority=None):
        self.config, self.namespace_authority = config, namespace_authority
        self.publication_authority = None
        # Read authority is explicit in the admitted config. Mutations never use
        # this client or fall back to a person's credential.
        self.reader = (
            Github(config["repository"]) if config.get("broker_reads") == "local_gh" else None
        )
        super().__init__(
            config["repository"],
            config["repository_id"],
            ScriptTransport(config, http, journal, run_id),
        )

    def read(self, path=""):
        return self.reader.read(path) if self.reader else super().read(path)

    def logs(self, job_id):
        if type(job_id) is not int or job_id <= 0 or self.reader:
            raise PolicyError("Cloud Actions logs require the native App reader")
        value = self.read(f"/actions/jobs/{job_id}/logs")
        if value.get("encoding") != "zlib-base64" or len(value.get("data", "")) > 50_000:
            raise PolicyError("Invalid native log response")
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(value["data"], validate=True), 2_000_001)
        if (
            len(raw) > 2_000_000
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
            or hashlib.sha256(raw).hexdigest() != value["sha256"]
        ):
            raise PolicyError("Native Actions logs are incomplete or changed")
        return raw.decode("utf-8")

    def ref(self, branch):
        if not self.reader:
            return super().ref(branch)
        # Matching refs returns [] for absence; gh's generic JSON reader deliberately
        # hides error bodies, so an auth/transport error must never mean "missing".
        rows = self.reader.read("/git/matching-refs/heads/" + quote(branch, safe="/"))
        exact = [r for r in rows if r.get("ref") == "refs/heads/" + branch]
        if not exact:
            return None
        if len(exact) != 1 or exact[0].get("object", {}).get("type") != "commit":
            raise PolicyError("GitHub ref identity is ambiguous or not a commit")
        return exact[0]["object"]["sha"]

    def scope(self):
        evidence = self.http.scope()
        if self.read().get("id") != self.repository_id:
            raise PolicyError("Native App repository identity differs")
        return evidence

    def observe_action(self, descriptor):
        from .namespace_client import role_for_config

        if role_for_config(self.config) == "child":
            if self.namespace_authority is None:
                raise PolicyError("Child recovery needs its original publication witness")
            events = [
                e
                for e in self.http.journal.events(descriptor["run_id"])
                if e["kind"] == "broker_intent" and e["data"]["key"] == descriptor["key"]
            ]
            if not events:
                raise PolicyError("Child recovery lacks its original intent")
            sequence = events[-1]["sequence"]
            self.namespace_authority.intent_checked(descriptor, sequence)
            proof = self.namespace_authority.witness(descriptor, sequence)
            if proof is None:
                raise PolicyError("Child recovery lacks its immutable publication witness")
            from .integration_refusals import reconcile_requests

            result = reconcile_requests(
                self.http,
                self.http.journal,
                descriptor,
                [
                    {
                        "method": "NS_ACTION",
                        "path": "/repos/" + self.repository + "/epic-namespace",
                        "payload": proof,
                    }
                ],
                config=self.config,
                mode_success=descriptor["operation"] in {"draft", "ready"},
            )
            if descriptor["operation"] in {"draft", "ready"} and result is None:
                raise PolicyError(
                    "Child PR mode needs its original successful typed helper response"
                )
            # A successful receipt authorizes the ordinary typed provider
            # observation; only a proven refusal short-circuits reconciliation.
            return None if result and result.get("completed") is True else result

    def ci_identity(self, pr):
        from .namespace_client import role_for_config

        if role_for_config(self.config) != "child":
            return super().ci_identity(pr)
        # Only the cached base SHA may catch up during exact-head CI collection.
        # The post-read namespace proof still checks it against owned graph history.
        return (
            pr.get("number"),
            pr.get("node_id"),
            pr.get("state"),
            pr.get("draft"),
            pr["head"]["sha"],
            pr["head"]["ref"],
            pr["head"]["repo"]["id"],
            pr["base"]["ref"],
            pr["base"]["repo"]["id"],
        )

    def model_base(self, doc, live_base):
        from .namespace_client import role_for_config

        if role_for_config(self.config) != "child":
            return live_base
        if self.namespace_authority is None:
            raise PolicyError("Child model revision needs explicit graph authority")
        from .namespace_revisions import model_base

        return model_base(self.namespace_authority, self, doc, live_base)

    def namespace_base_observation(self, doc, pr, base):
        from .namespace_revisions import pr_base_observation

        if self.namespace_authority is None:
            raise PolicyError("Child CI needs its original publication authority")
        return pr_base_observation(self.namespace_authority, self, doc, pr, base)

    def prepare_action(self, descriptor, sequence):
        from .namespace_client import role_for_config

        if role_for_config(self.config) == "child":
            if self.namespace_authority is None:
                raise PolicyError("Namespace child writes require explicit controller authority")
            self.namespace_authority.prepare(self, descriptor, sequence)

    def publication_base(self, branch, head, source_base):
        from .namespace_client import role_for_config

        if role_for_config(self.config) != "child":
            return source_base
        if self.namespace_authority is None:
            raise PolicyError("Namespace child PR needs its frozen publication target")
        return self.namespace_authority.target_for_pr(self, branch, head, source_base)

    def mutate(self, operation, payload):
        from .namespace_client import role_for_config

        if role_for_config(self.config) == "child":
            if self.namespace_authority is None:
                raise PolicyError("Namespace child writes require explicit controller authority")
            return self.namespace_authority.mutate(self.http, operation, payload)
        request = mutation_request(self.repository, operation, payload)
        return self.http.request(request["method"], request["path"], request["payload"])[0]


def github_broker(config, http, journal, run_id):
    if config.get("broker_transport", "environment") == "collegium_script":
        return NativeGithubApp(config, http, journal, run_id)
    return GithubApp.from_environment(config)
