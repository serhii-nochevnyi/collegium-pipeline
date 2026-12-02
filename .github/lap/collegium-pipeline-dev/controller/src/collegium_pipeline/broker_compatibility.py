"""Exact reviewed DEV protocol upgrades for frozen historical run bindings."""

# Full resource digests approve this protocol correction at these roles only.
# Normal repository/path/status/secret/trigger checks still run afterwards.
UPGRADES = (
    {
        "server": "https://agentic-platform.infrateam-dev.xyz",
        "project_id": "prj_9b04bbed49c94de99377ca21d628799f",
        "repository": "serhii-nochevnyi/collegium-pipeline",
        "role": "epic-child",
        "automation_id": "aut_9d4122dd125b4e7e9d06c8e3cc9a59d7",
        "before": "9b6209ee1af29d021989014ad28da722fd50388a253fd1200d11520ed1235ede",
        "after": "1a0decb4a883fe87f1ac132ca6f84085f668e16829636cd6b8939566f150f4d1",
    },
    {
        "server": "https://agentic-platform.infrateam-dev.xyz",
        "project_id": "prj_9b04bbed49c94de99377ca21d628799f",
        "repository": "serhii-nochevnyi/collegium-pipeline",
        "role": "integration",
        "automation_id": "aut_b0ebbd72f1bc4363b27e3fc4a0913019",
        "before": "e4cb7a582a92633b9faae9510d8bdcdbc0bf270511cf0ad9271df27a276aa5e5",
        "after": "dd7e909e8f3f987299c4a4e915b5f77429974d2c3f189767ea422f14b51aa941",
    },
    {
        "server": "https://agentic-platform.infrateam-dev.xyz",
        "project_id": "prj_9b04bbed49c94de99377ca21d628799f",
        "repository": "serhii-nochevnyi/collegium-pipeline",
        "role": "integration",
        "automation_id": "aut_b0ebbd72f1bc4363b27e3fc4a0913019",
        "before": "e4cb7a582a92633b9faae9510d8bdcdbc0bf270511cf0ad9271df27a276aa5e5",
        "after": "502ad4d4f837a49c04ce447533248854321ab1537c8d900fb630e5a638156cc6",
    },
)


def approved(config, row, actual):
    aid = config["native_broker"]["automation_id"]
    spec = config.get("epic_delivery") or {}
    for upgrade in UPGRADES:
        role_key = "integration_broker" if upgrade["role"] == "integration" else "native_broker"
        if (
            row.get("id") == aid == upgrade["automation_id"]
            and (spec.get(role_key) or {}).get("automation_id") == aid
            and all(config.get(k) == upgrade[k] for k in ("server", "project_id", "repository"))
            and config["native_broker"]["approved_digest"] == upgrade["before"]
            and actual == upgrade["after"]
        ):
            return True
    return False
