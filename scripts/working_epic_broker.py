"""Signed isolated service integration using the ordinary working path ceiling."""

import epic_service_broker as service

WORKING_PATHS = [
    "src/collegium_pipeline/",
    "tests/",
    "docs/",
    "README.md",
    "pyproject.toml",
    "uv.lock",
]


def fixed_scope(scope, policy):
    if (
        scope["repository"] != "serhii-nochevnyi/collegium-pipeline"
        or scope["base_branch"] != policy["base_branch"]
        or scope["base_branch"] != "collegium/" + policy["suite_id"]
        or scope["allowed_paths"] != WORKING_PATHS
        or policy.get("working_paths") != WORKING_PATHS
    ):
        raise ValueError("Working service scope differs from its fixed isolated suite")


if __name__ == "__main__":
    service.fixed_scope = fixed_scope
    service.native.execute = service.execute
    service.native.main()
