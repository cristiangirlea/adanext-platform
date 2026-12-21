"""Render a supplemental kubelet policy for approved local IPv4 node addresses."""
import ipaddress
import json
import sys

PRIVATE = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def main(addresses):
    try:
        nodes = [ipaddress.IPv4Address(address) for address in addresses]
        if (not nodes or len(set(nodes)) != len(nodes)
                or any(not any(node in network for network in PRIVATE) for node in nodes)):
            raise ValueError
    except ValueError:
        print("volume_nodes: supply distinct private IPv4 node addresses, one per argument", file=sys.stderr)
        return 1
    print(json.dumps({
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "identity-volume-nodes", "namespace": "telemetry"},
        "spec": {
            "podSelector": {"matchLabels": {"app": "identity-volume"}},
            "policyTypes": ["Egress"],
            "egress": [{
                "to": [{"ipBlock": {"cidr": f"{node}/32"}} for node in nodes],
                "ports": [{"protocol": "TCP", "port": 10250}],
            }],
        },
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
