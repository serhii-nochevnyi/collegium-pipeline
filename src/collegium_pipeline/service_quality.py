"""Opt-in DEV service validation; legacy admissions keep their original commands."""

import copy

from .credentials import DEV_SERVER
from .domain import PolicyError

NAME = "service-quality"
FILE = "service-quality-settings.json"
COMMANDS = [
    ["uv", "run", "--locked", "ruff", "check", "src", "scripts", "tests"],
    ["uv", "run", "--locked", "ruff", "format", "--check", "src", "scripts", "tests"],
    ["uv", "run", "--locked", "python", "-m", "unittest", "discover", "-s", "tests", "-v"],
]


def profile(config):
    if (
        config["server"] != DEV_SERVER
        or config["repository"] != "serhii-nochevnyi/collegium-pipeline"
        or config["execution_enabled"]
        or config["broker_enabled"]
    ):
        raise PolicyError("Service quality requires the disabled DEV pipeline repository profile")
    result = copy.deepcopy(config)
    result["validation_commands"] = copy.deepcopy(COMMANDS)
    result["repair_validation_commands"] = copy.deepcopy(COMMANDS)
    # The historical CI-fault fixture must remain in its own unchanged profile.
    result.pop("service_test", None)
    return result


def artifact_profile(config):
    """New admissions only; historical working-quality settings remain identical."""
    result = profile(config)
    if config.get("model_policy") != "claude" or any(
        b.get("harness") != "claude-code" for b in config["workers"].values()
    ):
        raise PolicyError("Working artifacts require the pinned Claude Bash/Read harness")
    result["candidate_export"] = True
    return result
