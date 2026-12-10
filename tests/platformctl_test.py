import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from platformctl import __main__ as cli, common, contract, settings, values  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures", "modules")
EXAMPLE = os.path.join(ROOT, "config", "platform.example.toml")


def config(profile="local", domain="lab.example.invalid", enabled=None):
    return {"profile": profile, "cluster": {"domain": domain}, "modules": {"enabled": enabled or []}}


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
            '  PLATFORM_MODULES: "a,b"\n'))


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
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = ["sample"]\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, err), (0, ""))
        self.assertIn('PLATFORM_MODULES: "sample"', out)

    def test_values_refuses_a_bad_config_and_prints_nothing(self):
        path = self.cfg_file('profile = "prod"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("profile must be one of", err)

    def test_values_refuses_when_a_module_breaks_the_contract(self):
        os.remove(os.path.join(self.sample, "README.md"))
        path = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
        code, out, err = self.run_main("values", "--settings", path, "--modules", self.modules)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("break the contract", err)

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
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
        out_path = os.path.join(self.tmp, "data", "platform-values.yaml")
        code, out, err = self.run_main("values", "--settings", good, "--modules", self.modules, "--out", out_path)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("wrote", out)
        with open(out_path, encoding="utf-8") as f:
            self.assertIn('PLATFORM_DOMAIN: "lab.example.invalid"', f.read())
        bad = self.cfg_file('profile = "prod"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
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
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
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
        good = self.cfg_file('profile = "local"\n[cluster]\ndomain = "lab.example.invalid"\n[modules]\nenabled = []\n')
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
