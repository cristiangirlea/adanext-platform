"""Optional local RS256 verifier for Keycloak workload access tokens."""
import jwt

from .model_identity import _identifier
from .model_keys import SigningKeys


ALGORITHM = "RS256"
MIN_RSA_BITS = 2048
REQUIRED = ("iss", "aud", "sub", "exp", "iat", "azp", "company", "typ", "kind")


def public_keys(entries):
    """The trusted publisher selects public signing keys for this deployment."""
    keys = {}
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get("kty") != "RSA" or entry.get("alg") != ALGORITHM
                or entry.get("use") != "sig" or not _identifier(entry.get("kid"))
                or entry["kid"] in keys or set(entry) != {"kty", "alg", "use", "kid", "n", "e"}):
            raise ValueError("expected distinct public RS256 signing keys")
        key = jwt.PyJWK.from_dict(entry, algorithm=ALGORITHM).key
        if key.key_size < MIN_RSA_BITS:
            raise ValueError("expected a signing key of at least 2048 bits")
        keys[entry["kid"]] = key
    return keys


def workload_verifier(path, *, issuer, audience):
    """Return a SigningKeys instance for WorkloadBindings.verify."""
    if not _identifier(audience):
        raise ValueError("expected a dedicated model audience")

    def build(entries):
        keys = public_keys(entries)

        def verify(credential):
            if not isinstance(credential, str):
                return None
            try:
                # The header only selects an existing key. It never sets policy.
                header = jwt.get_unverified_header(credential)
                kid = header.get("kid")
                if header.get("alg") != ALGORITHM or not _identifier(kid) or kid not in keys:
                    return None
                claims = jwt.decode(credential, keys[kid], algorithms=[ALGORITHM],
                                    issuer=issuer, audience=audience, options={"require": REQUIRED})
            except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError, RecursionError):
                return None
            if (claims["typ"] != "Bearer" or claims["kind"] != "workload"
                    or claims["aud"] not in (audience, [audience])
                    or type(claims["iat"]) is not int or type(claims["exp"]) is not int):
                return None
            return claims

        return verify

    return SigningKeys(path, issuer, build)
