"""The identity database's write-ahead log fits its volume, as rendered: every setting that lets WAL
grow is set by the module (the defaults allow a whole gigabyte or, for a replica's slot, no limit),
and the most WAL they let accumulate takes at most half the volume, so the data keeps the rest.
At a checkpoint PostgreSQL keeps what the slot or wal_keep_size still needs behind it, and new WAL
piles up on top of that until the next checkpoint, about max_wal_size: the two add up."""
import copy
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, "modules", "identity", "profiles", "local")
SETTINGS = ["max_wal_size", "min_wal_size", "wal_keep_size", "max_slot_wal_keep_size"]
MIB = 1024 * 1024
# PostgreSQL refuses to start when min_wal_size or max_wal_size is under two WAL segments (16 MB each).
SEGMENT = 16 * MIB
KUBERNETES = {"Ki": 1024, "Mi": MIB, "Gi": 1024 * MIB, "Ti": 1024 * 1024 * MIB}
POSTGRES = {"kB": 1024, "MB": MIB, "GB": 1024 * MIB, "TB": 1024 * 1024 * MIB}


def volume_bytes(size):
    m = re.fullmatch(r"(\d+)(Ki|Mi|Gi|Ti)", str(size))
    if not m:
        raise ValueError(f"volume size {size!r} is not a whole number of Ki, Mi, Gi or Ti")
    return int(m.group(1)) * KUBERNETES[m.group(2)]


def wal_bytes(value):
    # These settings count megabytes when they carry no unit; -1 means no limit.
    m = re.fullmatch(r"(-?\d+)\s*(kB|MB|GB|TB)?", str(value))
    if not m:
        raise ValueError(f"WAL setting {value!r} is not a size")
    number = int(m.group(1))
    return number if number < 0 else number * POSTGRES[m.group(2) or "MB"]


def wal_problems(cluster):
    """What lets the write-ahead log outgrow the cluster's volume, one line each."""
    spec = cluster["spec"]
    if "walStorage" in spec:
        return ["a separate WAL volume: hold its settings against that volume, not the data's"]
    volume = volume_bytes(spec["storage"]["size"])
    params = spec.get("postgresql", {}).get("parameters", {})
    missing = [k for k in SETTINGS if k not in params]
    if missing:
        return [f"{k} is not set, so a default lets WAL grow" for k in missing]
    # The operator's parameters are strings; a bare YAML number is refused by its schema.
    numbers = [k for k in SETTINGS if not isinstance(params[k], str)]
    if numbers:
        return [f"{k} is not a quoted string" for k in numbers]
    size = {k: wal_bytes(params[k]) for k in SETTINGS}
    problems = [f"{k} is under two WAL segments, so PostgreSQL does not start"
                for k in ("min_wal_size", "max_wal_size") if size[k] < 2 * SEGMENT]
    if size["max_slot_wal_keep_size"] < 0:
        problems.append("max_slot_wal_keep_size is unlimited: a stopped replica's slot keeps all WAL")
    if size["min_wal_size"] >= size["max_wal_size"]:
        problems.append("min_wal_size is not below max_wal_size")
    ceiling = size["max_wal_size"] + max(size["wal_keep_size"], size["max_slot_wal_keep_size"])
    if ceiling > volume / 2:
        problems.append(f"WAL may reach {ceiling / MIB:.0f} MiB, more than half the {volume / MIB:.0f} MiB volume")
    return problems


class IdentityWalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster = rendered.find(rendered.render(LOCAL), "Cluster", "keycloak-db", "keycloak")

    def test_the_wal_fits_half_the_volume(self):
        self.assertEqual(wal_problems(self.cluster), [])

    def test_each_way_to_outgrow_the_volume_is_caught(self):
        def changed(**params):
            c = copy.deepcopy(self.cluster)
            p = c["spec"]["postgresql"]["parameters"]
            for k, v in params.items():
                if v is None:
                    del p[k]
                else:
                    p[k] = v
            return wal_problems(c)

        for k in SETTINGS:
            self.assertEqual(changed(**{k: None}), [f"{k} is not set, so a default lets WAL grow"])
        self.assertEqual(changed(wal_keep_size=128), ["wal_keep_size is not a quoted string"])
        self.assertEqual(changed(min_wal_size="16MB"),
                         ["min_wal_size is under two WAL segments, so PostgreSQL does not start"])
        self.assertIn("max_wal_size is under two WAL segments, so PostgreSQL does not start",
                      changed(max_wal_size="16384kB"))
        self.assertIn("max_slot_wal_keep_size is unlimited: a stopped replica's slot keeps all WAL",
                      changed(max_slot_wal_keep_size="-1"))
        self.assertEqual(changed(max_wal_size="1GB"),
                         ["WAL may reach 1280 MiB, more than half the 1024 MiB volume"])
        # Each limit alone fits; together they do not.
        self.assertEqual(changed(max_wal_size="340MB"),
                         ["WAL may reach 596 MiB, more than half the 1024 MiB volume"])
        self.assertEqual(changed(wal_keep_size="512"),
                         ["WAL may reach 768 MiB, more than half the 1024 MiB volume"])
        self.assertEqual(changed(min_wal_size="256MB"), ["min_wal_size is not below max_wal_size"])
        smaller = copy.deepcopy(self.cluster)
        smaller["spec"]["storage"]["size"] = "512Mi"
        self.assertEqual(wal_problems(smaller), ["WAL may reach 512 MiB, more than half the 512 MiB volume"])
        separate = copy.deepcopy(self.cluster)
        separate["spec"]["walStorage"] = {"size": "1Gi"}
        self.assertEqual(len(wal_problems(separate)), 1)

    def test_sizes_are_read_in_their_units(self):
        self.assertEqual(volume_bytes("1Gi"), 1024 * MIB)
        self.assertEqual(wal_bytes("256MB"), 256 * MIB)
        self.assertEqual(wal_bytes("256"), 256 * MIB)
        self.assertEqual(wal_bytes("1GB"), 1024 * MIB)
        self.assertEqual(wal_bytes("32768kB"), 32 * MIB)
        self.assertEqual(wal_bytes("-1"), -1)
        for bad in ("1G", "lots"):
            with self.assertRaises(ValueError):
                volume_bytes(bad)
        for bad in ("1 gigabyte", "32768KB", "256mb"):
            with self.assertRaises(ValueError):
                wal_bytes(bad)


if __name__ == "__main__":
    unittest.main()
