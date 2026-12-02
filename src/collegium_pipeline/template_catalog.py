"""Installed-only template versions and read-only canonical profile selection."""

import json
import sqlite3
from contextlib import closing

from .domain import PolicyError
from .epic_templates import VALIDATION_ROOT, Registry, Template
from .store import Journal


class Catalog:
    def __init__(self, value, parents):
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "current", "templates"}
            or value["schema_version"] != "epic-template-registry/v1"
            or not isinstance(value["templates"], list)
            or not 1 <= len(value["templates"]) <= 32
            or len(json.dumps(value).encode()) > 256000
        ):
            raise PolicyError("Invalid installed epic template registry")
        self.templates = {}
        for entry in value["templates"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"digest", "parent_profile", "parent", "definition"}
                or entry["parent_profile"] != "working-artifacts"
                or entry["parent_profile"] not in parents
            ):
                raise PolicyError("Template registry requires its installed artifact parent")
            template = Template(entry["parent"], entry["definition"])
            if template.digest != entry["digest"] or template.digest in self.templates:
                raise PolicyError("Template version digest is inconsistent or duplicated")
            if (
                template.digest == value["current"]
                and entry["parent"] != parents[entry["parent_profile"]]
            ):
                raise PolicyError("Current template parent differs from installed settings")
            self.templates[template.digest] = template
        self.current = self.templates.get(value["current"])
        if self.current is None:
            raise PolicyError("Current epic template is missing from installed versions")
        self._recovery_parent = json.dumps(parents["working-artifacts"], sort_keys=True)

    def recovery_profile(self):
        # Shared final-target scope selects exact retained origins from Registry;
        # it never substitutes the current template's broker pins for an old root.
        return json.loads(self._recovery_parent)

    def registry(self, profiles):
        return Registry(profiles, templates=self.templates.values())

    def preflight_profile(self):
        # Validation UUID is never admitted or used as executable root authority.
        return self.current.profile(VALIDATION_ROOT)

    def selected(self, journal, registry, *, root=None, graph=None):
        if not isinstance(registry, Registry):
            raise PolicyError("Template selection requires the installed trusted Registry")
        if root is None and graph is not None:
            task = graph.get("epic") if isinstance(graph, dict) else None
            if not isinstance(task, dict) or any(
                not isinstance(task.get(k), str) for k in ("repository", "source", "source_id")
            ):
                raise PolicyError("Template graph requires its explicit canonical epic identity")
            row = journal.connection.execute(
                "SELECT id FROM runs WHERE repository=? AND source=? AND source_id=?",
                (task.get("repository"), task.get("source"), task.get("source_id")),
            ).fetchone()
            root = row[0] if row else None
        if root is None:
            return self.current, None
        profile = registry.for_run(journal, root)
        origin = profile.get("epic_origin")
        if (
            not origin
            or origin["root_id"] != root
            or origin["template_digest"] not in self.templates
        ):
            raise PolicyError("Selected root is not an installed canonical template epic")
        return self.templates[origin["template_digest"]], profile

    def jira_template(self, journal, registry, key, *, intake=None):
        if not journal.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='epics'"
        ).fetchone():
            return self.current
        aliases = {key}
        if intake is not None:
            from .epic_namespace import intake_checked

            intake_checked(intake)
            if intake["source"] != "jira":
                raise PolicyError("Canonical Jira lookup requires its Jira source binding")
            aliases.update((intake["key"], intake["issue_id"]))
        matches = []
        for row in journal.connection.execute("SELECT run_id,document FROM epics"):
            original = json.loads(row[1]).get("epic_intake", {})
            if original.get("source") == "jira" and aliases.intersection(
                {original.get("key"), original.get("issue_id")}
            ):
                if intake is not None and intake != original:
                    raise PolicyError("Jira key or immutable ID differs from its admitted intake")
                matches.append(self.selected(journal, registry, root=row[0])[0])
        if len(matches) > 1:
            raise PolicyError("Jira identity matches multiple admitted template roots")
        return matches[0] if matches else self.current

    def read_profile(self, state, registry, root):
        path = state / "journal.sqlite3"
        if not path.is_file():
            raise PolicyError("Template epic state is unavailable; recover its checkpoint first")
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            journal = object.__new__(Journal)
            journal.connection = db
            return self.selected(journal, registry, root=root)[1]
