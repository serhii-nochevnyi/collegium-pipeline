"""Build-only immutable helper source for already provisioned capabilities."""

import hashlib

from .domain import PolicyError


def retained_helper(root):
    raw = (root / "scripts/compat/native_github_broker_v1.py").read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != "1397e362fef1ed048ddeb306d8c5d393916c4fdf544e35a536413c4d4a7e346e"
    ):
        raise PolicyError("Retained native helper source changed")
    return raw.decode()


def publication_helper(root, config):
    if config.get("repair_pr_mode") == "draft":
        return (root / "scripts/native_github_broker.py").read_text()
    return retained_helper(root)


def namespace_v1_source(root, name):
    """Keep the already provisioned v1 namespace closure byte-identical."""
    sources = {
        "epic_namespace_broker.py": (
            "scripts/compat/epic_namespace_broker_v1.py",
            "9bf8b49ebe099d4b24d829b2493cfe289ceb912a57be26834db3d591f1c6f08c",
        ),
        "epic_namespace.py": (
            "scripts/compat/epic_namespace_v1.py",
            "740642f5e388138959ce58fa060f6c4bebad7df90536f9c8a089b093fdf64caa",
        ),
    }
    path, expected = sources[name]
    raw = (root / path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise PolicyError("Retained namespace helper source changed")
    return raw.decode()
