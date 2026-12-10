"""The evidence for a signing-key rotation step (README): which key signs the realm's tokens now, and
whether the gateway accepts a token signed with it. It asks for one mcp-smoke token, reads the key
id from that token's header, and sends that same token to the gateway. It changes nothing.

Usage: MCP_SMOKE_SECRET=... python modules/identity/tests/signing_key.py --kid KID [--domain D]
CA_FILE adds a CA bundle for a local certificate authority, as for the gateway's check.
Exit 0 only when the token is signed with KID and the gateway served it.
"""
import argparse
import base64
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# The gateway check's own client, so "served" means the same in both checks.
_SPEC = importlib.util.spec_from_file_location(
    "gateway_acceptance", os.path.join(HERE, "..", "..", "gateway", "tests", "acceptance.py"))
gateway = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gateway)


def signed_with(tok):
    """The key id in a JWT's header, or None when it has none or is not a JWT."""
    try:
        part = tok.split(".")[0]
        head = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, AttributeError):
        return None
    return head.get("kid") if isinstance(head, dict) else None


def probe(g, kid):
    tok = g.token("mcp-smoke")
    signer = signed_with(tok)
    status, _, reply = g.rpc(tok, "initialize", gateway.INIT)
    served = gateway.answered(status, reply)
    print(f"{'ok  ' if signer == kid else 'FAIL'} token signed with {signer}, expected {kid}")
    print(f"{'ok  ' if served else 'FAIL'} gateway answered that token: HTTP {status}, "
          f"{'served' if served else 'not served'}")
    return signer == kid and served


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--kid", required=True, help="the key id that should sign tokens now")
    ap.add_argument("--domain", help="the platform's domain (default: the settings)")
    args = ap.parse_args(argv)
    secret = os.environ.get("MCP_SMOKE_SECRET") or sys.exit("set MCP_SMOKE_SECRET")
    g = gateway.Gateway(gateway.domain_from(args), secret, os.environ.get("CA_FILE"))
    return 0 if probe(g, args.kid) else 1


if __name__ == "__main__":
    sys.exit(main())
