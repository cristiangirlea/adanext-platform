"""Bind locally verified workload claims to one registered model scope."""
from dataclasses import dataclass

from .model_route import Scope, ScopeDenied


@dataclass(frozen=True)
class Binding:
    subject: str
    client: str
    scope: Scope


def _identifier(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip()) and value == value.strip()


class WorkloadBindings:
    """Authenticate for LocalRoute using a trusted verifier and a fixed registry snapshot.

    The verifier checks the token signature, validity period and workload token type.
    It returns verified claims, None for invalid credentials, or raises on outage.
    """

    def __init__(self, registry, bindings, *, verify, issuer, audience):
        if not callable(verify):
            raise ValueError("a workload token verifier is required")
        if not _identifier(issuer) or not _identifier(audience):
            raise ValueError("supply the workload issuer and model audience")
        if not isinstance(bindings, (list, tuple)) or not bindings:
            raise ValueError("supply a nonempty sequence of workload bindings")
        registered = {Scope(row["company"], row["application"], row["environment"])
                      for row in registry.inventory()}
        self._bindings = {}
        for index, row in enumerate(bindings, 1):
            if (not isinstance(row, Binding) or not _identifier(row.subject)
                    or not _identifier(row.client) or not isinstance(row.scope, Scope)
                    or not all(_identifier(value) for value in vars(row.scope).values())):
                raise ValueError(f"workload binding {index}: expected subject, client and scope")
            if row.scope not in registered:
                raise ValueError(f"workload binding {index}: unregistered scope")
            if row.subject in self._bindings:
                raise ValueError(f"workload binding {index}: duplicate subject")
            self._bindings[row.subject] = row
        self._verify = verify
        self._issuer = issuer
        self._audience = audience

    def __call__(self, credential):
        claims = self._verify(credential)
        if not isinstance(claims, dict) or claims.get("iss") != self._issuer:
            return None
        audience = claims.get("aud")
        if audience != self._audience and audience != [self._audience]:
            return None
        if not all(_identifier(claims.get(key)) for key in ("sub", "azp", "company")):
            return None
        binding = self._bindings.get(claims["sub"])
        if (binding is None or binding.client != claims["azp"]
                or binding.scope.company != claims["company"]):
            raise ScopeDenied
        return binding.scope
