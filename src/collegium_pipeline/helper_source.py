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
