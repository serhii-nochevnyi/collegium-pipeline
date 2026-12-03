"""Controller dispatch after authenticated runtime activation; hooks stay explicit."""

import json
from pathlib import Path


def main(event, root, environ, http, hooks):
    from collegium_pipeline.cli import main as controller
    from collegium_pipeline.config import load_config
    from collegium_pipeline.domain import PolicyError

    if (root / "profiles.b85").exists():
        from collegium_pipeline.profile_bundle import materialize

        materialize(root)
    config_path = root / "settings.json"
    config = load_config(config_path)
    if event is None:
        event = json.loads(Path("/job/event.json").read_text()).get("data", {})
    if not isinstance(event, dict):
        raise PolicyError("Controller event data must be an object")
    action = event.get("action", "preflight")
    if "profile" in event and not (
        event["profile"] == "working"
        and action in {"ticket", "epic", "deliver", "reconcile"}
        or event["profile"]
        in {"epic-integration", "epic-execution", "epic-native", "epic-template"}
        and action in {"epic", "reconcile"}
        or event["profile"] in ("service-quality", "working-quality", "working-artifacts")
        and action == "ticket"
    ):
        raise PolicyError("Only an explicitly installed delivery profile may be selected")
    state = Path(environ.get("ARANARIUM_STATE_DIR", "/state")) / "collegium-pipeline"
    if action == "investigate":
        from collegium_pipeline.investigation_cloud import dispatch
        from collegium_pipeline.transport import JsonHttp

        investigation_config = load_config(root / "investigation-settings.json")
        key = environ.get("PIPELINE_CONTROL_KEY")
        http = http or (
            JsonHttp(investigation_config["server"], {"X-Api-Key": key}) if key else None
        )
        catalog_path = root / "investigation-mcp.json"
        catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else None
        delivery_config = None
        if event.get("operation") in {"decision-preview", "approve-decision"}:
            policy_path = root / "decision-policy.json"
            policy = json.loads(policy_path.read_text()) if policy_path.exists() else {}
            selected_profile = policy.get("delivery_profile", "working")
            if selected_profile == "epic-template":
                from collegium_pipeline.template_catalog import Catalog

                template_path = root / "epic-templates.json"
                if not template_path.exists():
                    raise PolicyError("Template decision policy requires its installed catalog")
                registered = Catalog(
                    json.loads(template_path.read_text()),
                    {"working-artifacts": load_config(root / "working-artifacts-settings.json")},
                )
                delivery_config = registered.preflight_profile()
            elif selected_profile == "working":
                delivery_config = load_config(root / "working-settings.json")
            else:
                raise PolicyError("Unknown installed investigation delivery target")
        return dispatch(
            event,
            state,
            investigation_config,
            environ,
            http,
            hooks,
            mcp_catalog=catalog,
            delivery_config=delivery_config,
        )
    if action in {
        "epic",
        "ticket",
        "deliver",
        "reconcile",
        "working-preflight",
        "working-service",
        "shutdown-service",
    }:
        from collegium_pipeline.recovery import recovery_profiles

        epic_config = load_config(root / "epic-settings.json")
        working_path = root / "working-settings.json"
        working_config = load_config(working_path) if working_path.exists() else None
        from collegium_pipeline.working_service import service_config

        working_service = service_config(working_config) if working_config else None
        quality_path = root / "service-quality-settings.json"
        quality_config = load_config(quality_path) if quality_path.exists() else None
        working_quality_path = root / "working-quality-settings.json"
        working_quality = (
            load_config(working_quality_path) if working_quality_path.exists() else None
        )
        artifacts_path = root / "working-artifacts-settings.json"
        artifacts_config = load_config(artifacts_path) if artifacts_path.exists() else None
        integration_path = root / "epic-delivery.json"
        integration_config = None
        if integration_path.exists():
            from collegium_pipeline.epic_profile import settings as epic_profile_settings

            if working_config is None:
                raise PolicyError("Reusable epic profile needs its ordinary working parent")
            integration_config = epic_profile_settings(
                working_config, json.loads(integration_path.read_text())
            )
        execution_path = root / "epic-execution.json"
        execution_config = None
        if execution_path.exists():
            from collegium_pipeline.epic_drive import settings as execution_settings

            if artifacts_config is None or integration_config is None:
                raise PolicyError("Epic execution needs its artifact and integration parents")
            execution_config = execution_settings(
                artifacts_config,
                json.loads(integration_path.read_text()),
                json.loads(execution_path.read_text()),
            )
        native_path = root / "epic-native.json"
        native_config = None
        if native_path.exists():
            from collegium_pipeline.epic_drive import settings as execution_settings

            if artifacts_config is None or not execution_path.exists():
                raise PolicyError("Native epic needs its artifact and execution parents")
            native_config = execution_settings(
                artifacts_config,
                json.loads(native_path.read_text()),
                json.loads(execution_path.read_text()),
            )
        profiles = recovery_profiles(
            config,
            epic_config,
            *([integration_config] if integration_config else []),
            *([execution_config] if execution_config else []),
            *([native_config] if native_config else []),
            *([working_config, working_service] if working_config else []),
            *([quality_config] if quality_config else []),
            *([working_quality] if working_quality else []),
            *([artifacts_config] if artifacts_config else []),
        )
        template_catalog = None
        template_path = root / "epic-templates.json"
        if template_path.exists():
            from collegium_pipeline.template_catalog import Catalog

            template_catalog = Catalog(
                json.loads(template_path.read_text()), {"working-artifacts": artifacts_config}
            )
            profiles = template_catalog.registry(profiles)
        if event.get("profile") == "epic-template":
            if template_catalog is None:
                raise PolicyError("Canonical epic templates are not installed")
            config_path, config, epic_config = (
                template_path,
                template_catalog.preflight_profile(),
                template_catalog.preflight_profile(),
            )
        if event.get("profile") == "service-quality":
            if quality_config is None:
                raise PolicyError("Service quality profile is not installed")
            config_path, config = quality_path, quality_config
        if event.get("profile") == "working-quality":
            if working_quality is None:
                raise PolicyError("Working quality profile is not installed")
            config_path, config = working_quality_path, working_quality
        if event.get("profile") == "working-artifacts":
            if artifacts_config is None:
                raise PolicyError("Working artifact profile is not installed")
            config_path, config = artifacts_path, artifacts_config
        if event.get("profile") == "working" or action == "working-preflight":
            if working_config is None:
                raise PolicyError("Working profile is not installed")
            config_path, config, epic_config = working_path, working_config, working_config
        if event.get("profile") == "epic-integration":
            if integration_config is None:
                raise PolicyError("Reusable epic profile is not installed")
            config_path, config, epic_config = (
                integration_path,
                integration_config,
                integration_config,
            )
        if event.get("profile") == "epic-execution":
            if execution_config is None:
                raise PolicyError("Long epic execution profile is not installed")
            config_path, config, epic_config = execution_path, execution_config, execution_config
        if event.get("profile") == "epic-native":
            if native_config is None:
                raise PolicyError("Native integration profile is not installed")
            config_path, config, epic_config = native_path, native_config, native_config
    if action == "shutdown-service":
        from collegium_pipeline.shutdown_service import run
        from collegium_pipeline.transport import JsonHttp

        key = environ.get("PIPELINE_CONTROL_KEY")
        if working_config is None or not key:
            raise PolicyError("Active shutdown service requires its installed DEV profile/key")
        http = http or JsonHttp(working_config["server"], {"X-Api-Key": key})
        return run(event, state, working_config, environ, http, hooks, profiles)
    if action == "working-service":
        from collegium_pipeline.transport import JsonHttp

        if working_service is None:
            raise PolicyError("Working service requires its installed working profile")
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Working service requires the project Vault key")
        http = http or JsonHttp(working_service["server"], {"X-Api-Key": key})
        return hooks["cloud_service"](
            event, state, working_service, environ, http, working=True, profiles=profiles
        )
    if action == "working-preflight":
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.recovery import intended_execution
        from collegium_pipeline.transport import JsonHttp

        if event != {"action": "working-preflight"}:
            raise PolicyError("Working preflight accepts no overrides")
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Working preflight requires its project Vault key")
        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        integrations = json.loads((root / "integrations.json").read_text())
        verified = hooks["verify_control"](config, integrations, http)
        if "aggregate_admission" in config:
            from scripts.aggregate.bindings import preflight

            verified["aggregate_admission"] = preflight(config, environ, http)
        print(
            "COLLEGIUM_WORKING_PREFLIGHT="
            + json.dumps(
                {
                    **verified,
                    "profile": "working",
                    "repository": config["repository"],
                    "base_branch": config["base_branch"],
                    "allowed_paths": config["allowed_paths"],
                    "native_broker": config["native_broker"],
                    "admission_config_digest": config_digest(intended_execution(config)),
                    "validation_commands": config["validation_commands"],
                    "pilot_selected": False,
                }
            )
        )
        return 0
    if action == "ticket":
        from collegium_pipeline.ticket_cloud import dispatch
        from collegium_pipeline.transport import JsonHttp

        key = environ.get("PIPELINE_CONTROL_KEY")
        http = http or (JsonHttp(config["server"], {"X-Api-Key": key}) if key else None)
        return dispatch(
            event,
            state,
            config,
            environ,
            http,
            hooks,
            profiles=profiles,
            jira_config=epic_config,
            state_config_path=root / "control-plane.json",
            projection_policy=json.loads((root / "jira-projection.json").read_text())
            if event.get("operation") in {"projection-preview", "projection-apply"}
            and (root / "jira-projection.json").exists()
            else None,
            projection_write_policy=json.loads((root / "jira-projection-write.json").read_text())
            if event.get("operation") == "projection-apply"
            and (root / "jira-projection-write.json").exists()
            else None,
        )
    if action == "epic":
        from collegium_pipeline.epic_cloud import dispatch
        from collegium_pipeline.target_registry import Registry as TargetRegistry
        from collegium_pipeline.transport import JsonHttp

        key = environ.get("PIPELINE_CONTROL_KEY")
        http = http or (JsonHttp(epic_config["server"], {"X-Api-Key": key}) if key else None)
        return dispatch(
            event,
            state,
            epic_config,
            environ,
            http,
            hooks,
            profiles=profiles,
            state_config_path=root / "control-plane.json",
            template_catalog=template_catalog if event.get("profile") == "epic-template" else None,
            target_registry=TargetRegistry(json.loads((root / "target-revisions.json").read_text()))
            if event.get("profile") == "epic-template"
            and (root / "target-revisions.json").is_file()
            else None,
            final_policy=json.loads((root / "epic-final-pr.json").read_text())
            if (root / "epic-final-pr.json").exists()
            else None,
            export_policy=json.loads((root / "jira-export.json").read_text())
            if event.get("operation") in {"export-preview", "export-jira", "reconcile-jira"}
            else None,
            decision_owner=json.loads((root / "decision-policy.json").read_text())[
                "investigation_owner"
            ]
            if event.get("operation") == "import-decision"
            else None,
        )
    if action == "working-epic-service":
        from collegium_pipeline.epic_service import run
        from collegium_pipeline.transport import JsonHttp
        from collegium_pipeline.working_epic import service_config

        parent = load_config(root / "working-settings.json")
        spec = json.loads((root / "working-epic-service.json").read_text())
        diagnostic = service_config(parent, spec)
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Working epic service requires its project Vault key")
        http = http or JsonHttp(diagnostic["server"], {"X-Api-Key": key})
        return run(
            event,
            state / "working-epic-service",
            diagnostic,
            environ,
            http,
            hooks,
            final_policy=json.loads((root / "epic-final-pr.json").read_text())
            if (root / "epic-final-pr.json").exists()
            else None,
        )
    if action == "epic-service":
        from collegium_pipeline.epic_service import run
        from collegium_pipeline.transport import JsonHttp

        diagnostic = load_config(root / "epic-service-settings.json")
        if config["execution_enabled"] or config["broker_enabled"]:
            raise PolicyError("Epic service requires disabled production settings")
        key = environ.get("PIPELINE_CONTROL_KEY")
        http = http or (JsonHttp(diagnostic["server"], {"X-Api-Key": key}) if key else None)
        archive = root / "epic-service-v1-settings.json"
        legacy = load_config(archive) if archive.exists() else None
        return run(
            event, state / "cloud-epic-service", diagnostic, environ, http, hooks, legacy=legacy
        )
    if action == "verify-control":
        if event != {"action": "verify-control"}:
            raise PolicyError("Control verification accepts no event parameters")
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Controller Vault key is required; no host credential fallback")
        from collegium_pipeline.transport import JsonHttp

        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        integrations = json.loads((root / "integrations.json").read_text())
        print(json.dumps(hooks["verify_control"](config, integrations, http)))
        return 0
    if action == "preflight":
        result = {
            "controller_packaged": True,
            "execution_enabled": config["execution_enabled"],
            "broker_enabled": config.get("broker_enabled", False),
            "worker_count": len(config["workers"]),
            "model_policy": config.get("model_policy"),
            "control_key_present": bool(environ.get("PIPELINE_CONTROL_KEY")),
            "state_directory": str(state),
            "agent_started": False,
            "cloud_checkpoint": (
                json.loads((state / "cloud-fence.json").read_text())
                if (state / "cloud-fence.json").exists()
                else None
            ),
            "no_dispatch_records": len(list((state / "no-dispatch").glob("*.json"))),
        }
        print(json.dumps(result))
        return 0
    if action == "recovery-probe":
        from collegium_pipeline.transport import JsonHttp

        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Controller Vault key is required for recovery probe")
        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        return hooks["recovery_probe"](event, state / "recovery-diagnostics", config, environ, http)
    if action == "service-test":
        from collegium_pipeline.transport import JsonHttp

        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Service diagnostic requires the controller Vault key")
        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        return hooks["cloud_service"](event, state / "cloud-service", config, environ, http)
    if action == "reconcile":
        if event != {
            "action": "reconcile",
            **({"profile": event["profile"]} if "profile" in event else {}),
        }:
            raise PolicyError("Reconciliation accepts no event-selected identities or payloads")
        key = environ.get("PIPELINE_CONTROL_KEY")
        if not key:
            raise PolicyError("Controller Vault key is required for recovery")
        from collegium_pipeline.transport import JsonHttp

        http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        result = hooks["reconcile_controller"](
            template_catalog.recovery_profile()
            if event.get("profile") == "epic-template"
            else config,
            state,
            http,
            key,
            profiles=profiles,
        )
        print(json.dumps(result))
        return 0
    if action == "state-probe":
        if event.get("mode", "").startswith("fenced-"):
            from collegium_pipeline.transport import JsonHttp

            key = environ.get("PIPELINE_CONTROL_KEY")
            if key:
                http = http or JsonHttp(config["server"], {"X-Api-Key": key})
        return hooks["state_probe"](event, state / "diagnostics", config, environ, http)
    if action not in {"prepare", "status", "deliver"}:
        raise PolicyError("Unknown controller action")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    common = ["--config", str(config_path), "--journal", str(state / "journal.sqlite3")]
    if action == "prepare":
        for key in ("task_id", "title", "requirements"):
            if not isinstance(event.get(key), str) or not event[key].strip():
                raise PolicyError("Prepare requires explicit task_id, title and requirements")
        from collegium_pipeline.config import config_digest
        from collegium_pipeline.domain import Task
        from collegium_pipeline.store import Journal

        # Admit the immutable event directly; a shared intake file races concurrent callers.
        task = Task(
            "text", event["task_id"], config["repository"], event["title"], event["requirements"]
        )
        journal = Journal(state / "journal.sqlite3")
        try:
            run_id = journal.admit(task, config_digest(config))
            result = {
                "run_id": run_id,
                "state": journal.get(run_id)["state"],
                "agent_started": False,
                "mode": config["mode"],
                "acceptance_digest": task.acceptance_digest,
            }
        finally:
            journal.close()
        print(json.dumps(result))
        return 0
    if action == "deliver":
        return hooks["cloud_delivery"](
            event, state, config, config_path, environ, http, controller, profiles=profiles
        )
    run_id = event.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise PolicyError("An existing run_id is required")
    return controller(["status", *common, "--run-id", run_id])
