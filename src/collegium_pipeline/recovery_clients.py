"""Observation clients selected from each operation's trusted frozen settings."""

from .domain import PolicyError


class ObservationGithub:
    def __init__(self, client):
        self._client = client

    def scope(self):
        return self._client.scope()

    def ref(self, *args, **kwargs):
        return self._client.ref(*args, **kwargs)

    def read(self, *args, **kwargs):
        return self._client.read(*args, **kwargs)

    def pages(self, *args, **kwargs):
        return self._client.pages(*args, **kwargs)

    def pr_evidence(self, *args, **kwargs):
        return self._client.pr_evidence(*args, **kwargs)

    def observe_action(self, descriptor):
        method = getattr(self._client, "observe_action", None)
        if method is not None:
            return method(descriptor)

    def publication_base(self, *args, **kwargs):
        method = getattr(self._client, "publication_base", None)
        return method(*args, **kwargs) if method is not None else args[-1]

    def mutate(self, *args, **kwargs):
        raise PolicyError("Recovery observation client cannot mutate GitHub")


def observation_client(profile, journal, root, *, http, provided, control_key=None, artifacts=None):
    if profile.get("broker_transport") == "collegium_script":
        if http is None:
            raise PolicyError("Native recovery needs explicit platform HTTP, not another broker")
        from .native_broker import NativeGithubApp

        client = NativeGithubApp(profile, http, journal, root)
        from .namespace_client import role_for_config

        if role_for_config(profile) == "child":
            from . import epic_namespace as namespace
            from .namespace_client import namespace_policy
            from .namespace_publication import Authority

            parent = profile["epic_origin"]["root_id"]
            references = [
                e["data"] for e in journal.events(parent) if e["kind"] == "epic_context_reference"
            ]
            if not references or not control_key or artifacts is None:
                raise PolicyError("Child recovery needs its original context, key and artifacts")
            frame = namespace.verified_request(
                references[-1]["observations"]["child"],
                namespace_policy(profile, "child"),
                control_key,
            )
            client.namespace_authority = Authority(
                profile,
                journal,
                http,
                artifacts,
                root,
                control_key,
                frame["native_identity"],
                observation_only=True,
            )
    else:
        # The local prototype supplies its own adapter; it has no native role grant.
        if provided is None:
            raise PolicyError("Prototype recovery requires its explicit GitHub adapter")
        client = provided
    return ObservationGithub(client)
