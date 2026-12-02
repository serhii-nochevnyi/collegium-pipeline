"""Verified decision admission into an exact installed current or retained template."""

import time

from .decision_handoff import verified_import
from .domain import PolicyError
from .epic_templates import VALIDATION_ROOT


def import_graph(catalog, registry, journal, factory, envelope, http, identity, event, key, owner):
    target = envelope.get("body", {}).get("target", {}) if isinstance(envelope, dict) else {}
    template = catalog.templates.get(target.get("template_digest"))
    if template is None or target.get("profile") != "epic-template":
        raise PolicyError("Decision target is not an installed epic template version")
    # Lookup is not authority: the existing shared seal/person/graph checks run
    # before canonical root admission, broker preparation or any worker launch.
    body, graph, link = verified_import(
        envelope, template.profile(VALIDATION_ROOT), http, identity, event, key, owner
    )
    with journal.transaction():
        selected, existing = catalog.selected(journal, registry, graph=graph)
        if existing is not None:
            if selected.digest != template.digest:
                raise PolicyError("Approved decision targets another retained root policy")
            engine = factory(existing)
            result = engine.load(existing["epic_origin"]["root_id"])
            if result.get("investigation_handoff") != link:
                raise PolicyError("Delivery identity has no matching approved handoff")
            return engine, {"run_id": existing["epic_origin"]["root_id"], **result}
        if body["evidence_expires_at"] is not None and body["evidence_expires_at"] <= time.time():
            raise PolicyError("Approved source observations expired before delivery admission")
        intake = {
            "source": "decision",
            "approval_id": envelope["approval_id"],
            "investigation_owner": owner,
            "investigation_run_id": body["source"]["run_id"],
            "graph_digest": body["graph_digest"],
        }
        engine, result = template.admit(journal, graph, factory, intake=intake, handoff=link)
        result = engine.pause(result["run_id"], True)
        engine.journal.record(result["run_id"], "approved_graph_imported", link)
        return engine, result
