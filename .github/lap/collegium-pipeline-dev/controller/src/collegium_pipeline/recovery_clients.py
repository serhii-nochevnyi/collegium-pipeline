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

    def mutate(self, *args, **kwargs):
        raise PolicyError("Recovery observation client cannot mutate GitHub")


def observation_client(profile, journal, root, *, http, provided):
    if profile.get("broker_transport") == "collegium_script":
        if http is None:
            raise PolicyError("Native recovery needs explicit platform HTTP, not another broker")
        from .native_broker import NativeGithubApp

        client = NativeGithubApp(profile, http, journal, root)
    else:
        # The local prototype supplies its own adapter; it has no native role grant.
        if provided is None:
            raise PolicyError("Prototype recovery requires its explicit GitHub adapter")
        client = provided
    return ObservationGithub(client)
