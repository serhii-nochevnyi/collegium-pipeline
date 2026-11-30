"""Fixed isolated epic overlay of the installed DEV working profile."""

from .credentials import DEV_SERVER
from .domain import PolicyError


def service_config(working, spec):
    if (
        working["server"] != DEV_SERVER
        or working["execution_enabled"]
        or working["broker_enabled"]
        or spec["base_branch"] != "collegium/" + spec["suite_id"]
        or spec.get("revision") != 2
        or spec.get("hold_seconds") != 0
        or spec["native_broker"] == working["native_broker"]
    ):
        raise PolicyError("Working epic requires its separate fixed DEV integration adapter")
    return {
        **working,
        "base_branch": spec["base_branch"],
        "native_broker": spec["native_broker"],
        "recovery_store": spec["recovery_store"],
        "epic": {**working["epic"], "jira": None, "scopes": {}},
        "epic_service_test": {
            **{
                k: spec[k]
                for k in (
                    "suite_id",
                    "baseline",
                    "main_sha",
                    "expires_at",
                    "revision",
                    "hold_seconds",
                )
            },
            "working_paths": working["allowed_paths"],
        },
    }


def broker_policy(config, spec):
    from .domain import digest
    from .epic_service import fixtures, graph, paths

    return {
        **{
            k: spec[k]
            for k in ("suite_id", "base_branch", "baseline", "main_sha", "ci_probe", "expires_at")
        },
        "working_paths": config["allowed_paths"],
        "fixtures": dict(zip(paths(), fixtures(2).values(), strict=True)),
        "graph_digest": digest(graph(config)),
    }
