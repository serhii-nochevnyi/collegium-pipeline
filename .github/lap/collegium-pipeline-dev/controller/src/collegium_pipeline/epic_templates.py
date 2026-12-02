"""Trusted installed templates and immutable per-root epic profile derivation.

Templates come from installed bundle files, never an intake event or a journal
profile blob. The origin stored in a journal/checkpoint is only a lookup key:
the complete configuration is reconstructed from those trusted template bytes.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict
from uuid import UUID

from .config import config_digest
from .domain import PolicyError, Task, digest
from .epic_drive import settings
from .epics import graph_checked

NAMESPACE = "collegium-integration/"
VALIDATION_ROOT = "00000000-0000-4000-8000-000000000000"


def canonical_root(root):
    try:
        value = str(UUID(root))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PolicyError("Epic profile requires a canonical root UUID") from exc
    if value != root:
        raise PolicyError("Epic profile requires a canonical root UUID")
    return root


def origin_checked(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "template_digest", "root_id"}
        or value["schema_version"] != "epic-origin/v1"
        or not isinstance(value["template_digest"], str)
        or len(value["template_digest"]) != 64
        or set(value["template_digest"]) - set("0123456789abcdef")
    ):
        raise PolicyError("Invalid derived epic profile origin")
    canonical_root(value["root_id"])
    return value


def config_origin_checked(config):
    origin = origin_checked(config["epic_origin"])
    spec = config.get("epic_delivery") or {}
    if (
        spec.get("schema_version") != "epic-delivery/v2"
        or spec.get("integration_branch") != NAMESPACE + origin["root_id"]
        or not config.get("epic_execution")
    ):
        raise PolicyError("Derived epic profile leaves its canonical integration ref")
    return origin


class Template:
    def __init__(self, parent, definition):
        if (
            not isinstance(definition, dict)
            or set(definition)
            != {"schema_version", "integration_namespace", "delivery", "execution"}
            or definition["schema_version"] != "epic-template/v1"
            or definition["integration_namespace"] != NAMESPACE
            or not isinstance(definition["delivery"], dict)
            or "integration_branch" in definition["delivery"]
            or definition["delivery"].get("schema_version") != "epic-delivery/v2"
            or not isinstance(parent, dict)
            or "epic_origin" in parent
        ):
            raise PolicyError("Configure an explicit trusted per-root epic template")
        # JSON copies make later mutations of the caller's dictionaries irrelevant.
        self._parent = json.dumps(parent, sort_keys=True)
        self._definition = json.dumps(definition, sort_keys=True)
        self._digest = digest({"parent": parent, "template": definition})
        self.profile(VALIDATION_ROOT)

    @property
    def digest(self):
        return self._digest

    def origin(self, root):
        return {
            "schema_version": "epic-origin/v1",
            "template_digest": self.digest,
            "root_id": canonical_root(root),
        }

    def profile(self, root, *, execution=False):
        if type(execution) is not bool:
            raise PolicyError("Derived epic execution selection must be boolean")
        parent, definition = json.loads(self._parent), json.loads(self._definition)
        spec = {**definition["delivery"], "integration_branch": NAMESPACE + canonical_root(root)}
        profile = settings(parent, spec, definition["execution"])
        profile["epic_origin"] = self.origin(root)
        if execution:
            profile.update(execution_enabled=True, broker_enabled=True)
        config_origin_checked(profile)
        return profile

    def admit(self, journal, graph, engine_factory, *, intake=None, handoff=None):
        """Allocate and bind the complete graph atomically, before any write effect."""
        from .epic_namespace import intake_checked

        intake = intake_checked(intake if intake is not None else {"source": "snapshot"})
        graph = graph_checked(graph, self.profile(VALIDATION_ROOT, execution=True))
        with journal.transaction():
            root = journal.admit(
                Task(**graph["epic"]),
                lambda root: config_digest(self.profile(root, execution=True)),
                purpose="epic",
                approved_decision=intake["source"] == "decision" and handoff is not None,
            )
            profile = self.profile(root, execution=True)
            engine = engine_factory(profile)
            if engine.journal is not journal or engine.config != profile:
                raise PolicyError("Epic admission factory changed its trusted profile or journal")
            existed = journal.connection.execute(
                "SELECT 1 FROM epics WHERE run_id=?", (root,)
            ).fetchone()
            result = engine.admit(
                graph, approved_decision=intake["source"] == "decision" and handoff is not None
            )
            doc = engine.load(root)
            previous_intake = doc.get("epic_intake", {"source": "snapshot"})
            if existed and previous_intake != intake:
                raise PolicyError("Canonical epic intake cannot change after admission")
            if handoff is not None:
                if (
                    intake["source"] != "decision"
                    or existed
                    and doc.get("investigation_handoff") != handoff
                ):
                    raise PolicyError("Approved handoff cannot replace another intake or seal")
                doc["investigation_handoff"] = handoff
            if doc.get("epic_intake") != intake or handoff is not None:
                doc["epic_intake"] = intake
                result = engine.save(root, doc)
            if result["run_id"] != root:
                raise PolicyError("Epic admission changed its canonical root")
            journal.connection.execute(
                "CREATE TABLE IF NOT EXISTS epic_profile_origins "
                "(run_id TEXT PRIMARY KEY REFERENCES runs(id), document TEXT NOT NULL)"
            )
            origin = self.origin(root)
            previous = journal.connection.execute(
                "SELECT document FROM epic_profile_origins WHERE run_id=?", (root,)
            ).fetchone()
            if previous and json.loads(previous[0]) != origin:
                raise PolicyError("Admitted epic template origin cannot change")
            if not previous:
                journal.connection.execute(
                    "INSERT INTO epic_profile_origins VALUES(?,?)",
                    (root, json.dumps(origin, sort_keys=True)),
                )
            validate_membership(journal, profile)
            return engine, result


def journal_origins(journal):
    if not journal.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epic_profile_origins'"
    ).fetchone():
        return []
    origins = []
    for row in journal.connection.execute(
        "SELECT run_id,document FROM epic_profile_origins ORDER BY run_id"
    ):
        value = origin_checked(json.loads(row[1]))
        if value["root_id"] != row[0]:
            raise PolicyError("Epic profile origin belongs to another canonical root")
        origins.append(value)
    return origins


def _admitted(journal, run, task, expected, purpose):
    row = journal.get(run)
    events = journal.events(run)
    if (
        row["config_digest"] != expected
        or row["task"] != json.dumps(task, sort_keys=True)
        or row["repository"] != task["repository"]
        or row["source"] != task["source"]
        or row["source_id"] != task["source_id"]
        or not events
        or events[0]["kind"] != "admitted"
        or events[0]["data"].get("purpose", "delivery") != purpose
        or events[0]["data"].get("acceptance_digest") != Task(**task).acceptance_digest
    ):
        raise PolicyError("Derived profile member differs from its immutable admission")


def validate_membership(journal, profile):
    """Check root, complete child map and every same-profile worker before effects."""
    origin = config_origin_checked(profile)
    root, expected = origin["root_id"], config_digest(profile)
    row = journal.connection.execute(
        "SELECT document FROM epics WHERE run_id=?", (root,)
    ).fetchone()
    if not row:
        raise PolicyError("Derived profile has no canonical epic graph")
    doc = json.loads(row[0])
    graph = graph_checked(doc["graph"], profile)
    binding = doc.get("epic_publication") or {}
    if (
        graph != doc["graph"]
        or doc["graph_digest"] != digest(graph)
        or binding.get("graph_digest") != digest(graph)
        or binding.get("profile_digest") != digest(profile["epic_delivery"])
        or binding.get("integration_branch") != NAMESPACE + root
        or binding.get("target_branch") != profile["epic_delivery"]["final_branch"]
        or set(doc["nodes"]) != {n["key"] for n in graph["tickets"]}
    ):
        raise PolicyError("Derived epic graph or publication binding changed")
    _admitted(journal, root, graph["epic"], expected, "epic")
    members = {root: graph["epic"]}
    children = {}
    for node in graph["tickets"]:
        child = canonical_root(doc["nodes"][node["key"]]["run_id"])
        if child in members:
            raise PolicyError("Derived epic repeats a canonical member")
        _admitted(journal, child, node["task"], expected, "delivery")
        owners = journal.connection.execute(
            "SELECT epic_id,ticket_key FROM epic_nodes WHERE run_id=?", (child,)
        ).fetchall()
        if [tuple(row) for row in owners] != [(root, node["key"])]:
            raise PolicyError("Derived child belongs to another canonical epic")
        members[child] = node["task"]
        children[node["key"]] = child
    actual = dict(
        journal.connection.execute(
            "SELECT ticket_key,run_id FROM epic_nodes WHERE epic_id=?", (root,)
        )
    )
    if actual != children:
        raise PolicyError("Derived epic child membership changed")
    from .epic_namespace import decision_graph, intake_checked, snapshot_task

    intake = intake_checked(doc.get("epic_intake", {"source": "snapshot"}))
    if intake["source"] == "snapshot" and any(not snapshot_task(t) for t in members.values()):
        raise PolicyError("Snapshot epic cannot claim canonical Jira or decision task identities")
    if intake["source"] == "jira" and (
        not profile.get("epic", {}).get("jira")
        or graph["epic"]["source_id"] != intake["issue_id"]
        or any(t["source"] != "jira" for t in members.values())
    ):
        raise PolicyError("Canonical Jira epic intake differs from its configured graph")
    if intake["source"] == "decision":
        handoff = doc.get("investigation_handoff") or {}
        if (
            not decision_graph(graph, intake)
            or graph["epic"]["source_id"]
            != (
                "investigation-decision:"
                + intake["investigation_run_id"]
                + ":"
                + handoff.get("subject_digest", "")
            )
            or intake["graph_digest"] != doc["graph_digest"]
            or any(
                handoff.get(k) != intake[k]
                for k in (
                    "approval_id",
                    "investigation_owner",
                    "investigation_run_id",
                    "graph_digest",
                )
            )
            or handoff.get("target", {}).get("profile") != "epic-template"
            or handoff["target"].get("template_digest") != origin["template_digest"]
        ):
            raise PolicyError("Decision epic lacks its exact verified approved handoff")
    all_members = set(members)
    for row in journal.connection.execute("SELECT * FROM runs WHERE config_digest=?", (expected,)):
        if row["id"] in members:
            continue
        task = json.loads(row["task"])
        parent, separator, job_key = task["source_id"].partition(":")
        if not separator or not job_key or parent not in members:
            raise PolicyError("Derived profile run is detached from its canonical epic")
        packet = json.loads(task["requirements"])
        revision = packet.get("revision") or {}
        if (
            packet.get("schema_version") != "delivery-packet/v1"
            or packet.get("run_id") != parent
            or packet.get("job_key") != job_key
            or packet.get("task") != members[parent]
            or revision.get("config_digest") != expected
            or revision.get("acceptance_digest") != Task(**members[parent]).acceptance_digest
        ):
            raise PolicyError("Derived worker packet belongs to another task or job")
        worker = asdict(
            Task(
                "text",
                parent + ":" + job_key,
                profile["repository"],
                "Delivery worker",
                task["requirements"],
            )
        )
        _admitted(journal, row["id"], worker, expected, "delivery_worker")
        all_members.add(row["id"])
    return all_members


class Registry(Mapping):
    """Static profiles plus exact trusted templates; derived profiles are not inputs."""

    def __init__(self, profiles=(), *, templates=()):
        self._static = {}
        for key, profile in dict(profiles).items():
            if profile.get("epic_origin") or config_digest(profile) != key:
                raise PolicyError("Registry static profiles must be exact installed settings")
            self._static[key] = json.dumps(profile, sort_keys=True)
        self._templates = {}
        for template in templates:
            if not isinstance(template, Template):
                raise PolicyError("Registry templates must come from trusted installed bytes")
            self._templates[template.digest] = template

    def __iter__(self):
        return iter(self._static)

    def __len__(self):
        return len(self._static)

    def __getitem__(self, key):
        return json.loads(self._static[key])

    def resolve(self, admitted_digest, *, origin=None):
        if origin is None:
            return self.get(admitted_digest)
        origin = origin_checked(origin)
        template = self._templates.get(origin["template_digest"])
        if template is None:
            raise PolicyError("Epic template is not in the installed trusted registry")
        for execution in (False, True):
            profile = template.profile(origin["root_id"], execution=execution)
            if config_digest(profile) == admitted_digest:
                return profile
        raise PolicyError("Derived profile differs from its trusted template and canonical root")

    def for_run(self, journal, run):
        row = journal.get(run)
        static = self.get(row["config_digest"])
        if static is not None:
            if static.get("epic_origin"):
                raise PolicyError("Derived epic profiles cannot be registered as static authority")
            return static
        for origin in journal_origins(journal):
            template = self._templates.get(origin["template_digest"])
            if template is None:
                raise PolicyError("Journal refers to an uninstalled epic template")
            profile = template.profile(origin["root_id"], execution=True)
            if config_digest(profile) == row["config_digest"]:
                if run not in validate_membership(journal, profile):
                    raise PolicyError("Recovery operation is not a member of its derived graph")
                return profile
        raise PolicyError("Recovery admission has no trusted static or derived profile")

    def origins(self, journal):
        origins = journal_origins(journal)
        for origin in origins:
            template = self._templates.get(origin["template_digest"])
            if template is None:
                raise PolicyError("Journal refers to an uninstalled epic template")
            validate_membership(journal, template.profile(origin["root_id"], execution=True))
        return origins

    def validate_journal(self, journal):
        origins = self.origins(journal)
        # A local validation pass, never a cache across journal mutations.
        members = {}
        for origin in origins:
            profile = self._templates[origin["template_digest"]].profile(
                origin["root_id"], execution=True
            )
            members[config_digest(profile)] = validate_membership(journal, profile)
        for row in journal.connection.execute("SELECT id,config_digest FROM runs"):
            if row["config_digest"] not in self._static and row["id"] not in members.get(
                row["config_digest"], set()
            ):
                raise PolicyError("Journal run has no trusted static or derived membership")
        return origins

    def validate_checkpoint(self, journal, value, *, origin_event=None, control_key=None):
        origins = self.validate_journal(journal)
        if value.get("epic_origins", []) != origins:
            raise PolicyError("Checkpoint template origins differ from imported canonical graphs")
        profile = self.for_run(journal, value["operation"]["run_id"])
        if value["config_digest"] != config_digest(profile) or value.get(
            "epic_origin"
        ) != profile.get("epic_origin"):
            raise PolicyError("Checkpoint operation belongs to another frozen profile origin")
        accepted_target = None
        if profile.get("epic_origin"):
            from .target_state import validated

            root = profile["epic_origin"]["root_id"]
            root_doc = json.loads(
                journal.connection.execute(
                    "SELECT document FROM epics WHERE run_id=?", (root,)
                ).fetchone()[0]
            )
            accepted_target = validated(profile, journal, root, root_doc, control_key)
        if (
            value["operation"].get("operation") == "epic_target_revision"
            and profile.get("epic_execution", {}).get("target_policy") is not None
        ):
            from .target_repo_witness import validate_checkpoint as target_checkpoint

            if not profile.get("epic_origin"):
                raise PolicyError("Repository target checkpoint requires its admitted root")
            target_checkpoint(profile, journal, root, value, control_key, origin_event=origin_event)
        if value["operation"].get("operation") == "epic_target_probe_close":
            from .target_probe_client import action_for as CloseActions

            if not profile.get("epic_origin") or accepted_target is None:
                raise PolicyError("Probe close checkpoint needs its authenticated adopted root")
            close = CloseActions(profile, journal, None, root, control_key)
            if close.descriptor() != value["operation"]:
                raise PolicyError("Probe close checkpoint differs from its original witness")
            if profile.get("epic_execution", {}).get("target_policy") is not None:
                from .target_repo_probe_witness import validate_checkpoint as probe_checkpoint

                probe_checkpoint(
                    profile, journal, root, value, control_key, origin_event=origin_event
                )
        if profile.get("epic_origin") and origin_event is not None:
            origin = profile["epic_origin"]
            if (
                origin_event.get("action") != "epic"
                or origin_event.get("profile") != "epic-template"
            ):
                raise PolicyError("Derived checkpoint lacks its native template intake")
            operation = origin_event.get("operation")
            if operation in {"start", "prepare"}:
                doc = json.loads(
                    journal.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?", (origin["root_id"],)
                    ).fetchone()[0]
                )
                if doc.get("epic_intake", {"source": "snapshot"}) != {"source": "snapshot"}:
                    raise PolicyError(
                        "Snapshot native start cannot authorize another intake source"
                    )
                if graph_checked(origin_event.get("graph"), profile) != doc["graph"]:
                    raise PolicyError("Native template intake differs from the accepted graph")
            elif operation in {"start-jira", "import-jira"}:
                doc = json.loads(
                    journal.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?", (origin["root_id"],)
                    ).fetchone()[0]
                )
                intake = doc.get("epic_intake", {})
                if intake.get("source") != "jira" or origin_event.get("key") not in {
                    intake.get("key"),
                    intake.get("issue_id"),
                }:
                    raise PolicyError("Native Jira template intake differs from its canonical epic")
            elif operation == "import-decision":
                doc = json.loads(
                    journal.connection.execute(
                        "SELECT document FROM epics WHERE run_id=?", (origin["root_id"],)
                    ).fetchone()[0]
                )
                intake = doc.get("epic_intake", {})
                envelope = origin_event.get("decision") or {}
                body = envelope.get("body") or {}
                if (
                    intake.get("source") != "decision"
                    or envelope.get("approval_id") != intake.get("approval_id")
                    or digest(body) != intake.get("approval_id")
                    or body.get("graph_digest") != intake.get("graph_digest")
                    or body.get("source", {}).get("run_id") != intake.get("investigation_run_id")
                    or body.get("source", {}).get("automation_id")
                    != intake.get("investigation_owner")
                    or body.get("target") != doc.get("investigation_handoff", {}).get("target")
                ):
                    raise PolicyError("Native decision import differs from its approved graph")
            elif operation == "refresh-final-target":
                from .target_registry import control_stop_checked

                if control_stop_checked(profile, journal, root, origin_event, value["identity"]):
                    if value["operation"].get("kind") != "tick":
                        raise PolicyError(
                            "Control stop authorizes only original member checkpoints"
                        )
                    # Pending original effects remain unresolved in the journal.
                    return
                from .target_authority import event as target_event
                from .target_revision import core_checked

                records = [
                    e["data"]
                    for e in journal.events(origin["root_id"])
                    if e["kind"] == "epic_target_prepared"
                ]
                if not records:
                    from .target_registry import stale_preview_checked

                    stale_preview_checked(profile, journal, root, origin_event, value["identity"])
                    if value["operation"] != {"kind": "tick", "run_id": root}:
                        raise PolicyError(
                            "Stale target preview authorizes only its root checkpoint"
                        )
                    return
                if len(records) != 1:
                    raise PolicyError("Target recovery lacks its original prepared witness")
                body = records[0]["body"]
                core = core_checked(body["prepared"]["core"], body["policy"])
                descriptor = value["operation"]
                if (
                    body["schema_version"] != "epic-target-prepared/v1"
                    or body["profile_digest"] != config_digest(profile)
                    or body["policy"]["root_id"] != origin["root_id"]
                    or origin_event != target_event(core, body["policy"])
                ):
                    raise PolicyError("Target checkpoint differs from its original native intent")
                original_effect = {
                    "kind": "broker",
                    "run_id": origin["root_id"],
                    "key": "target:" + digest(core),
                    "operation": "epic_target_revision",
                    "payload": core,
                }
                if descriptor != original_effect:
                    if accepted_target is None:
                        from .target_registry import refused_hold_checked

                        refused_hold_checked(
                            profile, journal, root, origin_event, value["identity"], control_key
                        )
                        if descriptor != {"kind": "tick", "run_id": root}:
                            raise PolicyError(
                                "A refused target write authorizes only its held root checkpoint"
                            )
                        return
                    if descriptor["run_id"] != root:
                        row = journal.get(descriptor["run_id"])
                        packet = json.loads(json.loads(row["task"])["requirements"])
                        revision = packet.get("revision") or {}
                        if (
                            descriptor["kind"] not in {"tick", "session_create", "prompt"}
                            or revision.get("head") != accepted_target["head"]
                            or revision.get("base") != accepted_target["base"]
                        ):
                            raise PolicyError(
                                "Target worker checkpoint belongs to another revision"
                            )
                    elif (
                        descriptor["kind"] == "broker"
                        and descriptor["operation"] == "epic_target_probe_close"
                    ):
                        pass  # Exact signed original close descriptor checked above.
                    elif descriptor["kind"] == "broker":
                        final = root_doc.get("final_pr") or {}
                        branch = "collegium/" + root
                        payload = descriptor["payload"]
                        if (
                            final.get("head") != accepted_target["head"]
                            or final.get("target_head") != accepted_target["base"]
                            or descriptor["operation"] not in {"branch", "pr"}
                            or descriptor["key"] != descriptor["operation"]
                        ):
                            raise PolicyError(
                                "Target final checkpoint lacks its accepted publication"
                            )
                        if descriptor["operation"] == "branch":
                            if payload != {
                                "ref": "refs/heads/" + branch,
                                "sha": accepted_target["head"],
                            }:
                                raise PolicyError("Target final branch changed its accepted head")
                        elif (
                            payload.get("head") != branch
                            or payload.get("base") != root_doc["epic_publication"]["target_branch"]
                            or payload.get("draft") is not False
                            or not payload.get("body", "").startswith(
                                "<!-- collegium-run:" + root + " -->\n\n"
                            )
                        ):
                            raise PolicyError("Target final PR changed its accepted scope")
                    elif descriptor["kind"] != "tick":
                        raise PolicyError("Unknown target progress checkpoint type")
            elif operation == "preview-final-target":
                if (
                    set(origin_event) != {"action", "operation", "profile", "run_id"}
                    or origin_event["run_id"] != root
                    or value["operation"] != {"kind": "tick", "run_id": root}
                ):
                    raise PolicyError("Target preview authorizes only its original root checkpoint")
            elif (
                operation not in {"resume", "tick", "pause", "cancel", "drain", "final-pr"}
                or origin_event.get("run_id") != origin["root_id"]
            ):
                # Jira/decision intake needs its canonical source binding in the
                # dispatcher before it can enter this authority chain.
                raise PolicyError("Derived checkpoint is not bound to its native epic root")
