import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from platformctl import __main__ as cli, common, contract, install, settings, values  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures", "modules")
EXAMPLE = os.path.join(ROOT, "config", "platform.example.toml")


# The [source], [slo], [limits] and [approval] tables every settings file needs.
LIMITS = ('[limits]\nuser_requests_per_second = 5\nuser_burst = 50\ncompany_requests_per_second = 100\n'
          'company_burst = 500\nmessage_bytes = 2097152\n[approval]\nmax_age = 300\n')
SOURCE = ('[source]\nurl = "https://git.example.invalid/platform.git"\nref = "v0.1.0"\n'
          '[slo]\navailability = 0.995\nlatency_seconds = 2.5\nlatency = 0.95\n' + LIMITS)


def config(profile="local", domain="lab.example.invalid", enabled=None, ref="v0.1.0",
           url="https://git.example.invalid/platform.git"):
    return {"profile": profile, "cluster": {"domain": domain}, "source": {"url": url, "ref": ref},
            "slo": {"availability": 0.995, "latency_seconds": 2.5, "latency": 0.95},
            "limits": {"user_requests_per_second": 5, "user_burst": 50, "company_requests_per_second": 100,
                       "company_burst": 500, "message_bytes": 2097152},
            "approval": {"max_age": 300},
            "modules": {"enabled": enabled or []}}


class Workspace(unittest.TestCase):
    """Each test gets its own copy of the fixture modules to change."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.modules = os.path.join(self.tmp, "modules")
        shutil.copytree(FIXTURES, self.modules)
        self.sample = os.path.join(self.modules, "sample")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, rel, text):
        path = os.path.join(self.modules, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def module_toml(self, name="sample", needs="[]", values='["PLATFORM_DOMAIN"]', profiles='["local", "cloud"]'):
        self.write(f"{name}/module.toml",
                   f'name = "{name}"\ndescription = "A test module."\nneeds = {needs}\n'
                   f'provides = []\nvalues = {values}\nprofiles = {profiles}\n')

    def add_module(self, name, needs="[]"):
        self.module_toml(name, needs=needs, values="[]")
        self.write(f"{name}/README.md", f"# {name}\n")
        self.write(f"{name}/profiles/local/kustomization.yaml", "resources: []\n")
        self.write(f"{name}/profiles/cloud/kustomization.yaml", "resources: []\n")

    def problems(self):
        return "\n".join(contract.lint(self.modules))


class ConfigTest(Workspace):
    def test_the_committed_example_is_valid(self):
        settings.check(common.load_toml(EXAMPLE), os.path.join(ROOT, "modules"))

    def test_a_config_naming_an_existing_module_is_valid(self):
        settings.check(config(enabled=["sample"]), self.modules)
        settings.check(config(profile="cloud", enabled=["sample"]), self.modules)

    def assertInvalid(self, cfg, words):
        with self.assertRaises(common.Invalid) as e:
            settings.check(cfg, self.modules)
        self.assertIn(words, str(e.exception))

    def test_unknown_and_missing_settings_are_errors(self):
        cfg = config()
        cfg["profle"] = "local"
        self.assertInvalid(cfg, "unknown setting profle")
        cfg = config()
        del cfg["cluster"]
        self.assertInvalid(cfg, "missing setting cluster")
        cfg = config()
        cfg["cluster"]["domian"] = "x"
        self.assertInvalid(cfg, "unknown setting domian")

    def test_profile_must_be_local_or_cloud(self):
        self.assertInvalid(config(profile="prod"), "profile must be one of local, cloud")

    def test_domain_must_be_a_lowercase_dns_name(self):
        for bad in ("Lab.example.invalid", "localhost", "lab.example.invalid.", "-a.example.invalid",
                    "a_b.example.invalid", "", "lab..invalid", 7):
            with self.subTest(domain=bad):
                self.assertInvalid(config(domain=bad), "cluster.domain")

    def test_domain_must_not_overlap_the_cluster_s_service_names(self):
        for bad in ("svc.cluster.local", "cluster.local", "mcp-test.svc.cluster.local", "a.b.svc.cluster.local"):
            with self.subTest(domain=bad):
                self.assertInvalid(config(domain=bad), "cluster.domain must not overlap the cluster's service names")
        # Only whole labels count: a name that merely ends in the same letters is apart.
        for good in ("lab.example.invalid", "svc.cluster.local.example.invalid", "xsvc.cluster.local",
                     "a.xsvc.cluster.local", "xcluster.local"):
            with self.subTest(domain=good):
                settings.check(config(domain=good), self.modules)

    def test_tables_must_be_tables(self):
        cfg = config()
        cfg["cluster"] = "lab.example.invalid"
        self.assertInvalid(cfg, "[cluster] must be a table")
        cfg = config()
        cfg["modules"] = ["sample"]
        self.assertInvalid(cfg, "[modules] must be a table")

    def test_enabled_must_name_existing_modules_once(self):
        self.assertInvalid(config(enabled=["missing"]), "names missing")
        self.assertInvalid(config(enabled=["sample", "sample"]), "twice")
        cfg = config()
        cfg["modules"]["enabled"] = "sample"
        self.assertInvalid(cfg, "must be a list")

    def test_a_module_needs_its_dependencies_enabled(self):
        self.add_module("base-mod")
        self.add_module("top", needs='["base-mod"]')
        self.assertInvalid(config(enabled=["top"]), "top needs base-mod")
        settings.check(config(enabled=["base-mod", "top"]), self.modules)

    def test_a_module_without_the_chosen_profile_is_refused(self):
        # A local-only module holds the contract; the settings refuse it under the cloud profile.
        self.add_module("local-only")
        self.module_toml("local-only", values="[]", profiles='["local"]')
        shutil.rmtree(os.path.join(self.modules, "local-only", "profiles", "cloud"))
        settings.check(config(profile="local", enabled=["local-only"]), self.modules)
        self.assertInvalid(config(profile="cloud", enabled=["local-only"]), "has no cloud profile")

    def test_a_missing_or_broken_file_is_reported(self):
        with self.assertRaises(common.Invalid) as e:
            common.load_toml(os.path.join(self.tmp, "absent.toml"))
        self.assertIn("not found", str(e.exception))
        bad = os.path.join(self.tmp, "bad.toml")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("profile = \n")
        with self.assertRaises(common.Invalid) as e:
            common.load_toml(bad)
        self.assertIn("not valid TOML", str(e.exception))


class ValuesTest(unittest.TestCase):
    def test_values_render_every_value_as_a_quoted_string(self):
        out = values.render(config(enabled=["a", "b"]))
        self.assertIn("  name: platform-values\n  namespace: flux-system\n", out)
        self.assertIn('  PLATFORM_DOMAIN: "lab.example.invalid"\n', out)
        self.assertIn('  PLATFORM_PROFILE: "local"\n', out)
        self.assertIn('  PLATFORM_MODULES: "a,b"\n', out)
        self.assertEqual(out, (
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: platform-values\n"
            "  namespace: flux-system\n"
            "data:\n"
            '  PLATFORM_PROFILE: "local"\n'
            '  PLATFORM_DOMAIN: "lab.example.invalid"\n'
            '  PLATFORM_MODULES: "a,b"\n'
            '  PLATFORM_SLO_AVAILABILITY: "0.995"\n'
            '  PLATFORM_SLO_LATENCY_SECONDS: "2.5"\n'
            '  PLATFORM_SLO_LATENCY: "0.95"\n'
            '  PLATFORM_LIMITS_USER_REQUESTS: "5"\n'
            '  PLATFORM_LIMITS_USER_BURST: "50"\n'
            '  PLATFORM_LIMITS_COMPANY_REQUESTS: "100"\n'
            '  PLATFORM_LIMITS_COMPANY_BURST: "500"\n'
            '  PLATFORM_LIMITS_MESSAGE_BYTES: "2097152"\n'
            '  PLATFORM_LIMITS_USER_PER_MINUTE: "350"\n'
            '  PLATFORM_LIMITS_COMPANY_PER_MINUTE: "6500"\n'
        '  PLATFORM_APPROVAL_MAX_AGE: "300"\n'))


class LintTest(Workspace):
    def test_the_sample_module_holds_the_contract(self):
        self.assertEqual(contract.lint(self.modules), [])

    def test_no_modules_folder_means_no_modules(self):
        self.assertEqual(contract.lint(os.path.join(self.tmp, "none")), [])

    def test_name_must_match_the_folder(self):
        with open(os.path.join(self.sample, "module.toml"), encoding="utf-8") as f:
            text = f.read()
        self.write("sample/module.toml", text.replace('"sample"', '"other"', 1))
        self.assertIn("but the folder is 'sample'", self.problems())

    def test_every_setting_is_required(self):
        self.write("sample/module.toml", 'name = "sample"\ndescription = "x"\n')
        self.assertIn("missing setting", self.problems())

    def test_profiles_must_exist_and_be_declared(self):
        shutil.rmtree(os.path.join(self.sample, "profiles", "cloud"))
        self.assertIn("profiles/cloud/kustomization.yaml is missing", self.problems())
        self.module_toml(profiles='["local"]')
        self.write("sample/profiles/staging/kustomization.yaml", "resources: []\n")
        self.assertIn("profiles/staging exists but module.toml does not list it", self.problems())
        self.module_toml(profiles='["local", "staging"]')
        self.assertIn("unknown profile 'staging'", self.problems())
        self.module_toml(profiles='["cloud"]')
        self.assertIn("every module has a local profile", self.problems())

    def test_placeholders_must_match_values(self):
        self.module_toml(values="[]")
        self.assertIn("${PLATFORM_DOMAIN}, which module.toml does not list in values", self.problems())
        self.module_toml(values='["PLATFORM_DOMAIN", "PLATFORM_PROFILE"]')
        self.assertIn("lists PLATFORM_PROFILE in values but no manifest uses it", self.problems())
        self.module_toml(values='["PLATFORM_DOMAIN", "PLATFORM_NOPE"]')
        self.write("sample/base/extra.yaml", "x: ${PLATFORM_NOPE}\n")
        self.assertIn("PLATFORM_NOPE, which the settings do not provide", self.problems())

    def test_needs_must_be_other_existing_modules_without_cycles(self):
        self.module_toml(needs='["missing"]')
        self.assertIn("needs missing, which is not a module", self.problems())
        self.module_toml(needs='["sample"]')
        self.assertIn("cannot need itself", self.problems())
        self.module_toml()
        self.add_module("a", needs='["b"]')
        self.add_module("b", needs='["a"]')
        self.assertIn("cycle", self.problems())

    def test_readme_and_name_rules(self):
        os.remove(os.path.join(self.sample, "README.md"))
        self.assertIn("README.md is missing", self.problems())
        self.add_module("Bad_Name")
        self.assertIn("lowercase letters", self.problems())

    def test_wrong_types_are_reported(self):
        self.write("sample/module.toml", 'name = "sample"\ndescription = ""\nneeds = []\nprovides = []\n'
                   'values = ["PLATFORM_DOMAIN"]\nprofiles = ["local", "cloud"]\n')
        self.assertIn("description must be a sentence", self.problems())
        self.write("sample/module.toml", 'name = "sample"\ndescription = "x"\nneeds = "a"\nprovides = []\n'
                   'values = ["PLATFORM_DOMAIN"]\nprofiles = ["local", "cloud"]\n')
        self.assertIn("needs must be a list of strings", self.problems())


class SourceTest(Workspace):
    def assertInvalid(self, cfg, words):
        with self.assertRaises(common.Invalid) as e:
            settings.check(cfg, self.modules)
        self.assertIn(words, str(e.exception))

    def test_a_tag_or_a_full_commit_is_accepted(self):
        for ref in ("v0.1.0", "release/v1.2.3", "0123456789abcdef0123456789abcdef01234567"):
            settings.check(config(ref=ref), self.modules)

    def test_a_branch_a_moving_name_or_a_short_hash_is_refused(self):
        for ref in ("refs/heads/main", "refs/tags/v1", "main", "master", "HEAD", "latest"):
            self.assertInvalid(config(ref=ref), "a branch is never followed")
        self.assertInvalid(config(ref="0123abc"), "give all 40 characters")
        self.assertInvalid(config(ref=7), "must be a tag or a full commit hash")

    def test_a_tag_git_would_refuse_is_refused(self):
        for ref in ("", "v1..2", "v1.lock", "a b", ".v1", "rel/.v1", "v1/", "/v1", "v1@{u}", "v1~1",
                    "v1^", "v1:x", "v1?", "v1*", "v1[", "v1\\x", "v1.", "x" * 129, "@", "release/\U0001F680",
                    "v1\x01", "v1\u00e9"):
            self.assertInvalid(config(ref=ref), "must be a tag name git accepts, in printable ASCII")

    def test_the_url_is_https_without_credentials(self):
        settings.check(config(url="https://git.example.invalid:8443/group/platform.git"), self.modules)
        settings.check(config(url="https://git.example.invalid/group/platform.git/"), self.modules)
        for url in ("http://git.example.invalid/p.git", "git@git.example.invalid:p.git",
                    "https://user:token@git.example.invalid/p.git", "https://user@git.example.invalid/p.git",
                    "https://git.example.invalid", "https://git.example.invalid/",
                    "https://git.example.invalid:99999/p.git", "https://git.example.invalid:0/p.git",
                    "https://git.example.invalid/p.git?x=1", "https://git.example.invalid/p.git#main",
                    "https://git.example.invalid/p.git?",
                    "https://git.example.invalid/p .git", "https:///p.git", "\x01https://git.example.invalid/p.git",
                    "https://git.example.invalid/p\x7f.git", "https://git.example.invalid//"):
            self.assertInvalid(config(url=url), "source.url must be an https URL")

    def test_the_source_table_is_exact(self):
        cfg = config()
        cfg["source"]["branch"] = "main"
        self.assertInvalid(cfg, "unknown setting branch")
        cfg = config()
        del cfg["source"]["ref"]
        self.assertInvalid(cfg, "missing setting ref")
        cfg = config()
        cfg["source"] = "x"
        self.assertInvalid(cfg, "[source] must be a table")


class SloTest(Workspace):
    def assertInvalid(self, cfg, words):
        with self.assertRaises(common.Invalid) as e:
            settings.check(cfg, self.modules)
        self.assertIn(words, str(e.exception))

    def slo(self, **change):
        cfg = config()
        cfg["slo"].update(change)
        return cfg

    def test_objectives_within_their_bounds_and_a_gateway_bound_are_accepted(self):
        for change in ({}, {"availability": 0.9, "latency": 0.9999}, {"latency_seconds": 1},
                       {"latency_seconds": 0.001}, {"latency_seconds": 80.0}):
            with self.subTest(change):
                settings.check(self.slo(**change), self.modules)

    def test_an_objective_outside_its_bounds_or_not_a_share_is_refused(self):
        for key in ("availability", "latency"):
            for bad in (0.89, 1.0, 0.99999, 1, "0.995", True, None):
                with self.subTest(key=key, value=bad):
                    self.assertInvalid(self.slo(**{key: bad}),
                                       f"slo.{key} must be a share between 0.9 and 0.9999, such as 0.995")

    def test_a_latency_threshold_that_is_not_a_gateway_bound_is_refused(self):
        for bad in (2.0, 0, -1, 100, "2.5", True):
            with self.subTest(value=bad):
                self.assertInvalid(self.slo(latency_seconds=bad),
                                   "slo.latency_seconds must be one of the gateway's histogram bounds: "
                                   "0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 80")

    def test_the_slo_table_is_exact(self):
        cfg = config()
        cfg["slo"] = 0.995
        self.assertInvalid(cfg, "[slo] must be a table")
        cfg = config()
        del cfg["slo"]["latency"]
        self.assertInvalid(cfg, "missing setting latency")
        cfg = config()
        cfg["slo"]["window"] = "14d"
        self.assertInvalid(cfg, "unknown setting window")

    def test_numbers_are_written_as_the_store_writes_a_bucket_bound(self):
        for value, text in ((1.0, "1"), (1, "1"), (2.5, "2.5"), (80.0, "80"), (0.001, "0.001"),
                            (0.025, "0.025"), (0.995, "0.995"), (0.9999, "0.9999")):
            with self.subTest(value=value):
                self.assertEqual(values.number(value), text)

    def test_substitute_replaces_platform_values_and_refuses_unknown_ones(self):
        cfg = config()
        cfg["slo"]["latency_seconds"] = 1.0
        self.assertEqual(values.substitute('le="${PLATFORM_SLO_LATENCY_SECONDS}" > ${PLATFORM_SLO_AVAILABILITY}', cfg),
                         'le="1" > 0.995')
        self.assertEqual(values.substitute("$labels {{ $value }} $x", cfg), "$labels {{ $value }} $x")
        # "$$" is Flux's escape for one literal "$", even before a platform value's name.
        self.assertEqual(values.substitute("$${PLATFORM_SLO_LATENCY} $${PLATFORM_NOPE} a$$b", cfg),
                         "${PLATFORM_SLO_LATENCY} ${PLATFORM_NOPE} a$b")
        # And scanning goes on after it, as in Flux: the inner value is still substituted.
        self.assertEqual(values.substitute("$${a-${PLATFORM_SLO_LATENCY}}", cfg), "${a-0.95}")
        for text, words in (("${PLATFORM_NOPE}", "${PLATFORM_NOPE} is not a platform value"),
                            ("${other}", "${other} is not a platform value"),
                            ("x ${PLATFORM_SLO_LATENCY", "an unclosed ${")):
            with self.subTest(text=text):
                with self.assertRaises(common.Invalid) as e:
                    values.substitute(text, cfg)
                self.assertEqual(str(e.exception), words)

    def test_a_settings_file_without_the_slo_table_is_refused(self):
        cfg = config()
        del cfg["slo"]
        self.assertInvalid(cfg, "missing setting slo")


class LimitsTest(Workspace):
    def assertInvalid(self, cfg, words):
        with self.assertRaises(common.Invalid) as e:
            settings.check(cfg, self.modules)
        self.assertIn(words, str(e.exception))

    def limits(self, **change):
        cfg = config()
        cfg["limits"].update(change)
        return cfg

    def test_limits_within_their_bounds_are_accepted(self):
        for change in ({}, {"user_requests_per_second": 1, "user_burst": 0, "company_requests_per_second": 1,
                            "company_burst": 0, "message_bytes": 1048576},
                       {"user_requests_per_second": 100000, "user_burst": 1000000,
                        "company_requests_per_second": 100000, "company_burst": 1000000,
                        "message_bytes": 33554432}):
            with self.subTest(change):
                settings.check(self.limits(**change), self.modules)

    def test_a_limit_outside_its_bounds_or_not_a_whole_number_is_refused(self):
        cases = {"user_requests_per_second": ("1 to 100000", 5, (0, 100001, 2.5, "5", True, None)),
                 "user_burst": ("0 to 1000000", 50, (-1, 1000001, 1.0, "50", False)),
                 "company_requests_per_second": ("1 to 100000", 100, (0, 100001, 100.0, True)),
                 "company_burst": ("0 to 1000000", 500, (-1, 1000001, "500")),
                 "message_bytes": ("1048576 to 33554432", 2097152, (1048575, 33554433, 2097152.0, True))}
        for key, (bounds, example, bads) in cases.items():
            for bad in bads:
                with self.subTest(key=key, value=bad):
                    change = {key: bad}
                    if key.startswith("user_") and isinstance(bad, int) and not isinstance(bad, bool) and bad > 100:
                        change["company_" + key[5:]] = bad  # keep the company at least the user
                    self.assertInvalid(self.limits(**change),
                                       f"limits.{key} must be a whole number from {bounds}, such as {example}")

    def test_a_company_is_never_held_tighter_than_one_of_its_users(self):
        self.assertInvalid(self.limits(user_requests_per_second=101),
                           "limits.company_requests_per_second must be at least limits.user_requests_per_second")
        self.assertInvalid(self.limits(user_burst=501), "limits.company_burst must be at least limits.user_burst")
        settings.check(self.limits(user_requests_per_second=100, user_burst=500), self.modules)

    def test_the_limits_table_is_exact(self):
        cfg = config()
        cfg["limits"] = 5
        self.assertInvalid(cfg, "[limits] must be a table")
        cfg = config()
        del cfg["limits"]["message_bytes"]
        self.assertInvalid(cfg, "missing setting message_bytes")
        cfg = config()
        cfg["limits"]["tool_requests_per_second"] = 1
        self.assertInvalid(cfg, "unknown setting tool_requests_per_second")
        cfg = config()
        del cfg["limits"]
        self.assertInvalid(cfg, "missing setting limits")

    def test_the_limits_render_as_whole_numbers(self):
        rendered = {name: fn(self.limits(user_requests_per_second=7, message_bytes=1048576))
                    for name, fn in values.VALUES.items() if name.startswith("PLATFORM_LIMITS_")}
        self.assertEqual(rendered, {"PLATFORM_LIMITS_USER_REQUESTS": "7", "PLATFORM_LIMITS_USER_BURST": "50",
                                    "PLATFORM_LIMITS_COMPANY_REQUESTS": "100", "PLATFORM_LIMITS_COMPANY_BURST": "500",
                                    "PLATFORM_LIMITS_MESSAGE_BYTES": "1048576",
                                    "PLATFORM_LIMITS_USER_PER_MINUTE": "470", "PLATFORM_LIMITS_COMPANY_PER_MINUTE": "6500"})

    def test_the_shared_minute_counts_hold_a_minute_of_calls_and_one_burst(self):
        for user, burst, expected in ((1, 0, "60"), (100000, 1000000, "7000000"), (5, 50, "350")):
            with self.subTest(user=user, burst=burst):
                lim = self.limits(user_requests_per_second=user, user_burst=burst,
                                  company_requests_per_second=100000, company_burst=1000000)
                self.assertEqual(values.VALUES["PLATFORM_LIMITS_USER_PER_MINUTE"](lim), expected)
                self.assertEqual(values.VALUES["PLATFORM_LIMITS_COMPANY_PER_MINUTE"](lim), "7000000")


class ApprovalTest(Workspace):
    def assertInvalid(self, cfg, words):
        with self.assertRaises(common.Invalid) as e:
            settings.check(cfg, self.modules)
        self.assertIn(words, str(e.exception))

    def approval(self, value):
        cfg = config()
        cfg["approval"]["max_age"] = value
        return cfg

    def test_a_max_age_within_its_bounds_is_accepted_and_renders_in_seconds(self):
        for value in (60, 300, 3600):
            with self.subTest(value):
                settings.check(self.approval(value), self.modules)
                self.assertEqual(values.VALUES["PLATFORM_APPROVAL_MAX_AGE"](self.approval(value)), str(value))

    def test_a_max_age_outside_its_bounds_or_not_whole_seconds_is_refused(self):
        for bad in (59, 3601, 0, -1, 300.0, "300", True, None):
            with self.subTest(bad):
                self.assertInvalid(self.approval(bad),
                                   "approval.max_age must be a whole number of seconds from 60 to 3600, such as 300")

    def test_the_approval_table_is_exact(self):
        cfg = config()
        cfg["approval"] = 300
        self.assertInvalid(cfg, "[approval] must be a table")
        cfg = config()
        cfg["approval"]["window"] = 1
        self.assertInvalid(cfg, "unknown setting window")
        cfg = config()
        del cfg["approval"]["max_age"]
        self.assertInvalid(cfg, "missing setting max_age")
        cfg = config()
        del cfg["approval"]
        self.assertInvalid(cfg, "missing setting approval")


class ClaimHealthTest(unittest.TestCase):
    def test_only_the_backup_s_claim_may_wait_for_its_first_pod(self):
        (failed, current), = [h[3:] for h in install.HEALTH if h[1] == "PersistentVolumeClaim"]

        def holds(expression, namespace, name, phase):
            # These two expressions use only what CEL and Python share, once && and || are words.
            words = expression.replace("&&", "and").replace("||", "or")
            return eval(words, {"__builtins__": {}}, {  # noqa: S307 - the repository's own constant
                "metadata": SimpleNamespace(namespace=namespace, name=name), "status": SimpleNamespace(phase=phase)})

        backup = ("keycloak", "keycloak-backup")
        for claim, phase, expected in ((backup, "Pending", True), (backup, "Bound", True), (backup, "Lost", False),
                                       (("other", "keycloak-backup"), "Pending", False),
                                       (("keycloak", "data"), "Pending", False), (("traces", "data"), "Bound", True)):
            with self.subTest(claim=claim, phase=phase):
                self.assertIs(holds(current, *claim, phase), expected)
                self.assertIs(holds(failed, *claim, phase), phase == "Lost")


class InstallTest(Workspace):
    def setUp(self):
        super().setUp()
        self.add_module("base-a")
        self.add_module("mid-b", needs='["base-a"]')
        self.add_module("top-c", needs='["mid-b", "base-a"]')

    def test_the_exact_objects_for_a_small_platform(self):
        out = install.render(config(enabled=["top-c", "base-a", "mid-b"]), self.modules)
        ready = ("status.conditions.exists(e, e.type == 'Ready' && e.status == 'True' && "
                 "(!has(e.observedGeneration) || e.observedGeneration == metadata.generation))")
        kustomization = """apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: platform-{name}
  namespace: flux-system
spec:
  interval: 10m
  retryInterval: 2m
  timeout: 10m
  path: "./modules/{name}/profiles/local"
  prune: true
  wait: true
  healthCheckExprs:
    - apiVersion: v1
      kind: PersistentVolumeClaim
      failed: "status.phase == 'Lost'"
      current: "status.phase == 'Bound' || (status.phase == 'Pending' && metadata.namespace == 'keycloak' && metadata.name == 'keycloak-backup')"
    - apiVersion: cert-manager.io/v1
      kind: Certificate
      current: "{ready}"
    - apiVersion: cert-manager.io/v1
      kind: ClusterIssuer
      current: "{ready}"
    - apiVersion: cert-manager.io/v1
      kind: Issuer
      current: "{ready}"
    - apiVersion: helm.toolkit.fluxcd.io/v2
      kind: HelmRelease
      inProgress: "status.observedGeneration != metadata.generation || status.conditions.exists(e, e.type == 'Reconciling' && e.status == 'True')"
      failed: "status.conditions.exists(e, e.type == 'Stalled' && e.status == 'True')"
      current: "status.conditions.exists(e, e.type == 'Ready' && e.status == 'True')"
  sourceRef:
    kind: GitRepository
    name: platform
{depends}  postBuild:
    substituteFrom:
      - kind: ConfigMap
        name: platform-values
"""
        expected = """apiVersion: source.toolkit.fluxcd.io/v1
kind: GitRepository
metadata:
  name: platform
  namespace: flux-system
spec:
  interval: 10m
  url: "https://git.example.invalid/platform.git"
  ref:
    tag: "v0.1.0"
---
""" + kustomization.format(name="base-a", depends="", ready=ready) + "---\n" + kustomization.format(
            name="mid-b", depends="  dependsOn:\n    - name: platform-base-a\n", ready=ready) + "---\n" + kustomization.format(
            name="top-c", depends="  dependsOn:\n    - name: platform-base-a\n    - name: platform-mid-b\n", ready=ready)
        self.assertEqual(out, expected)

    def test_a_commit_is_pinned_as_a_commit_and_the_profile_picks_the_path(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        out = install.render(config(profile="cloud", enabled=["base-a"], ref=sha), self.modules)
        self.assertIn(f'    commit: "{sha}"\n', out)
        self.assertNotIn("tag:", out)
        self.assertIn('path: "./modules/base-a/profiles/cloud"', out)

    def test_order_puts_every_module_after_its_needs(self):
        modules, _ = install.order(self.modules, ["top-c", "sample", "mid-b", "base-a"])
        self.assertEqual(modules, ["base-a", "mid-b", "sample", "top-c"])

    def test_a_cycle_is_refused(self):
        self.module_toml("base-a", needs='["top-c"]', values="[]")
        with self.assertRaises(common.Invalid) as e:
            install.order(self.modules, ["base-a", "mid-b", "top-c"])
        self.assertIn("modules base-a, mid-b, top-c need each other in a cycle", str(e.exception))

    def test_the_rendered_objects_parse_as_yaml_documents(self):
        # The output is text built line by line: kustomize, which needs no cluster, must read every
        # object in it and keep each value.
        kubectl = shutil.which("kubectl")
        self.assertIsNotNone(kubectl, "kubectl is needed for this check (make check needs it too)")
        build = os.path.join(self.tmp, "build")
        os.makedirs(build)
        with open(os.path.join(build, "flux.yaml"), "w", encoding="utf-8", newline="\n") as f:
            f.write(install.render(config(enabled=["top-c", "base-a", "mid-b"], ref="release/v1.2.3_rc-1+b.2"),
                                   self.modules))
        with open(os.path.join(build, "kustomization.yaml"), "w", encoding="utf-8", newline="\n") as f:
            f.write("resources:\n  - flux.yaml\n")
        r = subprocess.run([kubectl, "kustomize", build], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("\nkind: Kustomization\n"), 3)
        self.assertIn("kind: GitRepository", r.stdout)
        self.assertIn("tag: release/v1.2.3_rc-1+b.2\n", r.stdout)
        self.assertIn("- name: platform-mid-b", r.stdout)


class CliWorkspace(Workspace):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def cfg_file(self, text):
        path = os.path.join(self.tmp, "platform.local.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class CliTest(CliWorkspace):
    def test_values_prints_the_configmap(self):
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = ["sample"]\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, err), (0, ""))
        self.assertIn('PLATFORM_MODULES: "sample"', out)

    def test_values_refuses_a_bad_config_and_prints_nothing(self):
        path = self.cfg_file('profile = "prod"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("profile must be one of", err)

    def test_values_refuses_when_a_module_breaks_the_contract(self):
        os.remove(os.path.join(self.sample, "README.md"))
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("break the contract", err)

    def test_flux_prints_the_install_objects_or_nothing(self):
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE +
                             '[modules]\nenabled = ["sample"]\n')
        code, out, err = self.run_main("flux", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("name: platform-sample\n", out)
        bad = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n'
                            '[source]\nurl = "https://git.example.invalid/p.git"\nref = "refs/heads/main"\n'
                            '[slo]\navailability = 0.995\nlatency_seconds = 2.5\nlatency = 0.95\n' + LIMITS +
                            '[modules]\nenabled = ["sample"]\n')
        code, out, err = self.run_main("flux", "--settings", bad, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("a branch is never followed", err)

    def test_flux_refuses_a_module_whose_needs_are_not_enabled(self):
        self.add_module("needy", needs='["sample"]')
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE +
                             '[modules]\nenabled = ["needy"]\n')
        code, out, err = self.run_main("flux", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("module needy needs sample, which is not enabled", err)

    def test_flux_writes_its_file_whole(self):
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE +
                             '[modules]\nenabled = ["sample"]\n')
        target = os.path.join(self.tmp, "out", "platform-flux.yaml")
        code, out, _ = self.run_main("flux", "--settings", path, "--modules", self.modules, "--out", target)
        self.assertEqual((code, out), (0, f"flux: wrote {os.path.normpath(target)}\n"))
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), install.render(common.load_toml(path), self.modules))

    def test_flux_leaves_an_existing_output_alone_when_the_settings_are_invalid(self):
        target = os.path.join(self.tmp, "platform-flux.yaml")
        with open(target, "w", encoding="utf-8") as f:
            f.write("earlier output\n")
        bad = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
        code, out, err = self.run_main("flux", "--settings", bad, "--modules", self.modules, "--out", target)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("missing setting approval, limits, slo, source", err)
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "earlier output\n")

    def test_flux_never_writes_over_its_settings_file(self):
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE +
                             '[modules]\nenabled = []\n')
        with open(path, encoding="utf-8") as f:
            before = f.read()
        code, out, err = self.run_main("flux", "--settings", path, "--modules", self.modules, "--out", path)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("is the settings file", err)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)

    def test_flux_refuses_a_cycle(self):
        self.add_module("one", needs='["two"]')
        self.add_module("two", needs='["one"]')
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE +
                             '[modules]\nenabled = ["one", "two"]\n')
        code, out, err = self.run_main("flux", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("break the contract", err)

    def test_a_module_name_ending_in_a_dash_breaks_the_contract(self):
        self.add_module("worker-")
        code, out, err = self.run_main("lint", "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("does not end with a dash", err)

    def test_a_missing_local_config_says_so(self):
        code, _, err = self.run_main("values", "--settings", os.path.join(self.tmp, "absent.toml"), "--modules", self.modules)
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_check_settings_and_lint_exit_codes(self):
        self.assertEqual(self.run_main("check-settings", EXAMPLE, "--modules", self.modules)[0], 0)
        self.assertEqual(self.run_main("lint", "--modules", self.modules)[0], 0)
        os.remove(os.path.join(self.sample, "README.md"))
        code, _, err = self.run_main("lint", "--modules", self.modules)
        self.assertEqual(code, 1)
        self.assertIn("README.md is missing", err)


class ContractEdgesTest(Workspace):
    def test_a_module_without_module_toml_keeps_its_other_problems(self):
        os.makedirs(os.path.join(self.modules, "Bad_Name"))
        out = self.problems()
        self.assertIn("lowercase letters", out)
        self.assertIn("module.toml: not found", out)

    def test_profiles_must_be_folders(self):
        shutil.rmtree(os.path.join(self.sample, "profiles"))
        self.write("sample/profiles", "not a folder\n")
        self.assertIn("profiles must be a folder", self.problems())

    def test_a_profile_that_is_a_file_has_no_kustomization(self):
        shutil.rmtree(os.path.join(self.sample, "profiles", "cloud"))
        self.write("sample/profiles/cloud", "x\n")
        self.assertIn("profiles/cloud/kustomization.yaml is missing", self.problems())

    def test_a_stray_file_in_profiles_is_reported(self):
        self.write("sample/profiles/notes.txt", "x\n")
        self.assertIn("profiles/notes.txt exists but module.toml does not list it", self.problems())

    def test_other_substitutions_are_refused_and_escapes_allowed(self):
        self.write("sample/base/script.yaml", "run: echo ${HOME}\n")
        out = self.problems()
        self.assertIn("${HOME}, which Flux would replace", out)
        self.assertIn("$${HOME}", out)
        self.write("sample/base/script.yaml", "run: echo $${HOME} $${PLATFORM_PROFILE}\n")
        self.assertEqual(self.problems(), "")

    def test_a_default_is_refused(self):
        self.write("sample/base/extra.yaml", "x: ${PLATFORM_DOMAIN:=lab.example.invalid}\n")
        self.assertIn("${PLATFORM_DOMAIN:=lab.example.invalid}, which Flux would replace", self.problems())

    def test_generator_inputs_count_and_files_outside_applied_folders_do_not(self):
        self.module_toml(values='["PLATFORM_DOMAIN", "PLATFORM_PROFILE"]')
        self.write("sample/base/app.conf", "profile=${PLATFORM_PROFILE}\n")
        self.assertEqual(self.problems(), "")
        self.write("sample/tests/check.sh", "echo ${ANYTHING}\n")
        self.assertEqual(self.problems(), "")

    def test_a_cloud_profile_is_optional_but_checked_when_listed(self):
        self.module_toml(profiles='["local"]')
        shutil.rmtree(os.path.join(self.sample, "profiles", "cloud"))
        self.assertEqual(self.problems(), "")
        self.module_toml(profiles='["local", "cloud"]')
        self.assertIn("profiles/cloud/kustomization.yaml is missing", self.problems())

    def test_the_local_profile_is_required(self):
        self.module_toml(profiles='["cloud"]')
        shutil.rmtree(os.path.join(self.sample, "profiles", "local"))
        self.assertIn("every module has a local profile", self.problems())

    def test_an_escape_does_not_hide_a_substitution_in_a_module_file(self):
        self.write("sample/base/script.yaml", "run: $${prefix-${HOME}}\n")
        self.assertIn("${HOME}, which Flux would replace", self.problems())

    def test_tests_and_admin_folders_are_allowed_and_never_substituted(self):
        # Their scripts may hold ${...} meant for another program; Flux never applies them.
        self.write("sample/tests/check.py", "x = '${HOME}'\n")
        self.write("sample/admin/tool.py", "x = '${vault.key}'\n")
        self.assertEqual(self.problems(), "")

    def test_a_folder_outside_base_and_profiles_is_refused(self):
        self.write("sample/extra/configmap.yaml", "x: ${HOME}\n")
        self.assertIn("extra is not part of a module", self.problems())

    def test_a_required_folder_that_does_not_exist_is_a_problem(self):
        missing = os.path.join(self.tmp, "nowhere")
        self.assertEqual(contract.lint(missing), [])
        self.assertEqual(contract.lint(missing, required=True), [f"{missing}: not a folder"])


class CliEdgesTest(CliWorkspace):
    def test_an_explicit_modules_folder_must_exist(self):
        code, _, err = self.run_main("lint", "--modules", os.path.join(self.tmp, "typo"))
        self.assertEqual(code, 1)
        self.assertIn("not a folder", err)

    def test_values_out_writes_the_whole_file_only_when_valid(self):
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        out_path = os.path.join(self.tmp, "data", "platform-values.yaml")
        code, out, err = self.run_main("values", "--settings", good, "--modules", self.modules, "--out", out_path)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("wrote", out)
        with open(out_path, encoding="utf-8") as f:
            self.assertIn('PLATFORM_DOMAIN: "lab.example.invalid"', f.read())
        bad = self.cfg_file('profile = "prod"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        code, _, _ = self.run_main("values", "--settings", bad, "--modules", self.modules, "--out", out_path)
        self.assertEqual(code, 1)
        with open(out_path, encoding="utf-8") as f:
            self.assertIn('PLATFORM_DOMAIN: "lab.example.invalid"', f.read())  # the earlier file is kept
        self.assertEqual(sorted(os.listdir(os.path.dirname(out_path))), ["platform-values.yaml"])


def make_dir_link(link, target):
    """A symbolic link to a folder, or on Windows without the right to make one, a junction."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(target, link)


class OutputLinkTest(CliWorkspace):
    def test_values_out_refuses_a_folder_that_links_elsewhere(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        victim = os.path.join(outside, "platform-values.yaml")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("keep me\n")
        data = os.path.join(self.tmp, "checkout", ".data")
        os.makedirs(os.path.dirname(data))
        make_dir_link(data, outside)
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        code, out, err = self.run_main("values", "--settings", good, "--modules", self.modules,
                                       "--out", os.path.join(data, "platform-values.yaml"))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("reached through a link", err)
        with open(victim, encoding="utf-8") as f:
            self.assertEqual(f.read(), "keep me\n")

    def test_a_relative_path_through_a_linked_folder_is_refused(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "deeper"))
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(checkout)
        make_dir_link(os.path.join(checkout, ".data"), outside)
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        old = os.getcwd()
        os.chdir(checkout)
        try:
            code, _, err = self.run_main("values", "--settings", good, "--modules", self.modules,
                                         "--out", os.path.join(".data", "deeper", "platform-values.yaml"))
        finally:
            os.chdir(old)
        self.assertEqual(code, 1)
        self.assertIn("reached through a link", err)
        self.assertEqual(os.listdir(os.path.join(outside, "deeper")), [])


    def test_a_path_through_a_link_and_back_out_never_reaches_the_settings_file(self):
        # checkout/link/../platform.local.toml is the settings file once normalized; a POSIX kernel
        # would resolve it under the link's target. It must be refused either way.
        outside = os.path.join(self.tmp, "outside", "inner")
        os.makedirs(outside)
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(checkout)
        make_dir_link(os.path.join(checkout, "link"), outside)
        settings_file = os.path.join(checkout, "platform.local.toml")
        text = 'profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n'
        with open(settings_file, "w", encoding="utf-8") as f:
            f.write(text)
        target = os.path.join(checkout, "link", "..", "platform.local.toml")
        code, out, err = self.run_main("flux", "--settings", settings_file, "--modules", self.modules, "--out", target)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("is the settings file", err)
        with open(settings_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), text)

    def test_a_path_through_a_link_and_back_out_is_written_where_it_was_checked(self):
        # checkout/link/../out.yaml: the folder a POSIX kernel would resolve it to is under the
        # link's target, not the checkout; the file must land in the checkout or nowhere.
        outside = os.path.join(self.tmp, "outside", "inner")
        os.makedirs(outside)
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(checkout)
        make_dir_link(os.path.join(checkout, "link"), outside)
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n' + SOURCE + '[modules]\nenabled = []\n')
        target = os.path.join(checkout, "link", "..", "out.yaml")
        code, _, err = self.run_main("flux", "--settings", good, "--modules", self.modules, "--out", target)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(os.path.isfile(os.path.join(checkout, "out.yaml")))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "outside")), ["inner"])

class RenderedTest(CliWorkspace):
    def check(self, text):
        old = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            return self.run_main("check-rendered", self.sample)
        finally:
            sys.stdin = old

    def test_a_declared_value_and_an_escape_pass(self):
        self.assertEqual(self.check("host: a.${PLATFORM_DOMAIN}\nrun: $${HOME}\n")[0], 0)

    def test_an_undeclared_value_or_another_substitution_fails(self):
        code, _, err = self.check("p: ${PLATFORM_PROFILE}\nrun: ${HOME}\n")
        self.assertEqual(code, 1)
        self.assertIn("${PLATFORM_PROFILE}, which module.toml does not list", err)
        self.assertIn("${HOME}, which Flux would replace", err)

    def test_a_profile_pulling_in_a_folder_outside_its_module_is_checked(self):
        kubectl = shutil.which("kubectl")
        self.assertIsNotNone(kubectl, "kubectl is needed for this check (make check needs it too)")
        self.write("other/base/kustomization.yaml", "resources:\n- cm.yaml\n")
        self.write("other/base/cm.yaml",
                   "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: other\ndata:\n  run: ${HOME}\n")
        self.write("sample/profiles/local/kustomization.yaml",
                   "namespace: sample\nresources:\n- ../../base\n- ../../../other/base\n")
        build = subprocess.run([kubectl, "kustomize", os.path.join(self.sample, "profiles", "local")],
                               capture_output=True, text=True, check=True).stdout
        code, _, err = self.check(build)
        self.assertEqual(code, 1)
        self.assertIn("${HOME}", err)

    def test_an_escape_does_not_hide_a_substitution_inside_it(self):
        code, _, err = self.check("run: $${prefix-${HOME}}\n")
        self.assertEqual(code, 1)
        self.assertIn("${HOME}, which Flux would replace", err)

    def test_an_unclosed_substitution_fails(self):
        code, _, err = self.check("run: ${HOME\n")
        self.assertEqual(code, 1)
        self.assertIn("unclosed ${", err)

    def test_a_declared_value_the_settings_do_not_provide_fails(self):
        self.module_toml(values='["PLATFORM_DOMAIN", "PLATFORM_NOPE"]')
        code, _, err = self.check("x: ${PLATFORM_NOPE}\n")
        self.assertEqual(code, 1)
        self.assertIn("${PLATFORM_NOPE}, which the settings do not provide", err)

    def test_a_generator_input_is_checked_in_the_build(self):
        kubectl = shutil.which("kubectl")
        self.assertIsNotNone(kubectl, "kubectl is needed for this check (make check needs it too)")
        self.write("sample/profiles/local/app.conf", "home=${HOME}\n")
        self.write("sample/profiles/local/kustomization.yaml",
                   "namespace: sample\nresources:\n- ../../base\n"
                   "configMapGenerator:\n- name: app\n  files:\n  - app.conf\n")
        build = subprocess.run([kubectl, "kustomize", os.path.join(self.sample, "profiles", "local")],
                               capture_output=True, text=True, check=True).stdout
        self.assertIn("home=${HOME}", build)
        code, _, err = self.check(build)
        self.assertEqual(code, 1)
        self.assertIn("${HOME}", err)

    def test_options_cannot_be_abbreviated(self):
        for argv in (["values", "--o", "x"], ["values", "--ou", "x"], ["lint", "--mod", "m"]):
            with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
                cli.main(argv)
            self.assertEqual(raised.exception.code, 2, argv)


if __name__ == "__main__":
    unittest.main()
