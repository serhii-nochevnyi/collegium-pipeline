"""Provision one new immutable paused DEV namespace role; never update an old helper."""

import argparse
import json
from pathlib import Path

from collegium_pipeline.config import load_config
from collegium_pipeline.credentials import local_platform
from collegium_pipeline.domain import PolicyError
from collegium_pipeline.epic_templates import config_origin_checked
from collegium_pipeline.namespace_package import automation, checked

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile", required=True, help="Trusted generated template preflight JSON"
    )
    parser.add_argument("--role", required=True, choices=["child", "integration"])
    parser.add_argument("--name", required=True)
    parser.add_argument("--output", help="Write nonsecret binding receipt after apply")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    config = load_config(args.profile)
    config_origin_checked(config)
    body = automation(ROOT, config, args.role, args.name)
    if not args.apply:
        print(
            json.dumps(
                {
                    "name": body["name"],
                    "role": args.role,
                    "status": body["status"],
                    "project_id": body["project_id"],
                    "repositories": body["repositories"],
                    "secrets": body["secrets"],
                    "command": body["command"],
                    "code_bytes": sum(len(v.encode()) for v in body["code"]["files"].values()),
                    "applied": False,
                }
            )
        )
        return
    http = local_platform(server=config["server"])
    rows, _ = http.request("GET", "/api/automations?project_id=" + config["project_id"])
    found = [r for r in rows["automations"] if r["name"] == body["name"]]
    if len(found) > 1:
        raise PolicyError("Namespace helper name is ambiguous")
    if found:
        row, _ = http.request("GET", "/api/automations/" + found[0]["id"])
    else:
        row, _ = http.request("POST", "/api/automations", body)
    code, _ = http.request("GET", "/api/automations/" + row["id"] + "/code")
    result = {"name": body["name"], **checked(row, code, body), "status": "paused", "applied": True}
    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
