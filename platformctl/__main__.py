"""The command line.

  python -m platformctl values [--settings FILE] [--modules DIR] [--out FILE]
                                                                   # validate; print or write the ConfigMap
  python -m platformctl flux [--settings FILE] [--modules DIR] [--out FILE]
                                                   # validate; print or write the Flux install objects
  python -m platformctl check-settings FILE [--modules DIR]        # validate one settings file
  python -m platformctl catalog FILE --inventory FILE [--settings FILE] [--format routes|ada] [--out FILE]
  python -m platformctl permissions POLICY --directory FILE --company NAME --subject ID --server NAME
                                (--list | --tool NAME)             # evaluate a proposed group policy
  python -m platformctl registry propose REQUEST --routes FILE      # print a candidate for review
  python -m platformctl registry record --latest FILE --candidate FILE --combined FILE
  python -m platformctl registry verify --latest FILE --candidate FILE --combined FILE --record FILE
  python -m platformctl registry list FILE                           # show registered applications
  python -m platformctl registry resolve FILE --company NAME --application NAME --environment NAME --alias NAME
  python -m platformctl transport http PROFILE ORIGINAL --out HTTP
  python -m platformctl transport stdio PROFILE ORIGINAL --http HTTP --receipt DIGEST --out RESTORED
  python -m platformctl diagnose-mcp [--duplicates] [--json] [--sources]          # count local MCP processes on Windows
  python -m platformctl memory-history --samples COUNT [--interval SECONDS]    # stream local Windows memory as JSON Lines
  python -m platformctl workstation FILE                           # preview a loopback MCP route
  python -m platformctl lint [--modules DIR]                       # check every module
  kubectl kustomize DIR | python -m platformctl check-rendered MODULE_DIR
                                                   # check what Flux will substitute in a build

Problems go to stderr with exit code 1; nothing goes to stdout when the input is invalid.
Options must be spelled in full: an abbreviation such as --o is refused, so permission rules that
match an option's name cannot be sidestepped.
"""
import argparse
import os
import sys
import tempfile

from . import catalog, contract, install, permissions, proposal, registry, review, settings, transport, values, workstation
from .common import DEFAULT_MODULES, DEFAULT_SETTINGS, Invalid, load_toml


def is_link(path):
    """A symbolic link, or on Windows a junction (which os.path.islink does not report before 3.12)."""
    if os.path.islink(path):
        return True
    if os.name == "nt" and os.path.exists(path):
        parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        expected = os.path.join(parent, os.path.basename(os.path.abspath(path)))
        return os.path.normcase(os.path.realpath(path)) != os.path.normcase(expected)
    return False


def no_links(path):
    """Refuse a target reached through a link, so writing to it can never replace a file somewhere
    else (a .data folder that links out of the checkout). A relative path is checked folder by
    folder; an absolute one at its own folder and file, since system folders above may be links."""
    path = os.path.normpath(path)
    parts = path.split(os.sep)
    if os.path.isabs(path):
        to_check = [os.path.dirname(path), path]
    else:
        to_check = [os.path.join(*parts[:i]) for i in range(1, len(parts) + 1)]
    for p in to_check:
        if is_link(p):
            raise Invalid(f"{path}: {p} is reached through a link; write to a plain folder and file")


def write_atomically(path, text):
    """Write the whole file or nothing: a temporary file in the same folder, then a rename. The
    path checked for links is the path written."""
    path = os.path.normpath(path)
    no_links(path)
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".platformctl-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def check_rendered(module_dir, text):
    try:
        spec = contract.load(os.path.dirname(os.path.abspath(module_dir)), os.path.basename(os.path.abspath(module_dir)))
    except Invalid as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    problems = contract.rendered_problems(text, spec["values"], module_dir)
    for p in problems:
        print(p, file=sys.stderr)
    return 1 if problems else 0


class ReviewParser(argparse.ArgumentParser):
    """Do not repeat private arguments in diagnostics for either review operation."""

    def error(self, message):
        super().error("registry review: check --latest, --candidate, --combined and --record for verify")


class ProposalParser(argparse.ArgumentParser):
    """Keep supplied values out of proposal syntax diagnostics, including subparser errors."""

    def error(self, message):
        super().error("registry propose: unexpected or missing arguments, REQUEST --routes FILE required")


class TransportParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "error: check the transport arguments with transport --help\n")


class HistoryParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "error: check the options with memory-history --help\n")


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "error: check the options with diagnose-mcp --help\n")


class WorkstationParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, "error: workstation requires one profile file\n")


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser
    if arguments[:1] == ["diagnose-mcp"]:
        parser = DiagnosticParser
    elif arguments[:1] == ["memory-history"]:
        parser = HistoryParser
    elif arguments[:1] == ["transport"]:
        parser = TransportParser
    elif arguments[:1] == ["workstation"]:
        parser = WorkstationParser
    elif arguments[:2] == ["registry", "propose"]:
        parser = ProposalParser
    elif arguments[:2] in (["registry", "record"], ["registry", "verify"]):
        parser = ReviewParser
    ap = parser(prog="platformctl", description="Validate settings and modules.", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("values", help="validate the settings and print the ConfigMap", allow_abbrev=False)
    v.add_argument("--settings", default=DEFAULT_SETTINGS)
    v.add_argument("--modules")
    v.add_argument("--out", help="write the ConfigMap to this file, whole or not at all")
    f = sub.add_parser("flux", help="validate the settings and print the Flux objects that install the modules",
                       allow_abbrev=False)
    f.add_argument("--settings", default=DEFAULT_SETTINGS)
    f.add_argument("--modules")
    f.add_argument("--out", help="write the objects to this file, whole or not at all")
    c = sub.add_parser("check-settings", help="validate one settings file", allow_abbrev=False)
    c.add_argument("settings")
    c.add_argument("--modules")
    l = sub.add_parser("lint", help="check every module against the contract", allow_abbrev=False)
    l.add_argument("--modules")
    r = sub.add_parser("check-rendered", allow_abbrev=False,
                       help="check a kustomize build (stdin) of a module's profile")
    r.add_argument("module", help="the module's folder, whose module.toml lists its values")
    cat = sub.add_parser("catalog", help="render approved server routes or read-only client settings",
                         allow_abbrev=False)
    cat.add_argument("catalog")
    cat.add_argument("--inventory", required=True, help="release manifests as a Kubernetes JSON List")
    cat.add_argument("--format", choices=("routes", "ada"), default="routes")
    cat.add_argument("--settings", default=DEFAULT_SETTINGS)
    cat.add_argument("--modules")
    cat.add_argument("--out")
    p = sub.add_parser("permissions", help="evaluate group rules locally", allow_abbrev=False)
    p.add_argument("policy", help="TOML group rules")
    p.add_argument("--directory", required=True, help="TOML directory snapshot")
    p.add_argument("--company", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--server", required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="list permitted names for this server")
    mode.add_argument("--tool", help="evaluate one tool (exit 3 if denied)")
    transport.arguments(sub)
    diag = sub.add_parser("diagnose-mcp", help="measure local MCP processes on Windows", allow_abbrev=False)
    diag.add_argument("--duplicates", action="store_true", help="compare launches and private RAM by owner")
    diag.add_argument("--json", action="store_true", help="print a versioned JSON report")
    diag.add_argument("--sources", action="store_true", help="read verified instance source labels from stdin")
    history = sub.add_parser("memory-history", help="stream Windows memory as JSON Lines", allow_abbrev=False)
    history.add_argument("--samples", type=int, required=True, help="number of samples (1 to 1440)")
    history.add_argument("--interval", type=int, default=30, help="seconds between reads (5 to 60, default 30)")
    ws = sub.add_parser("workstation", help="preview a loopback MCP route", allow_abbrev=False)
    ws.add_argument("profile", help="workstation HTTP profile in TOML")
    reg = sub.add_parser("registry", help="prepare or inspect offline model registrations", allow_abbrev=False)
    operations = reg.add_subparsers(dest="operation", required=True)
    candidate = operations.add_parser("propose", help="print a registration for review", allow_abbrev=False)
    candidate.add_argument("request", help="team request in TOML")
    candidate.add_argument("--routes", action="append", required=True, metavar="FILE",
                           help="operator route selection in TOML")
    for operation, description in (("record", "check an addition and print its file digests"),
                                   ("verify", "check an addition against a saved review record")):
        check = operations.add_parser(operation, help=description, allow_abbrev=False)
        for role in review.SNAPSHOTS:
            check.add_argument(f"--{role}", required=True, action="append", metavar="FILE")
        if operation == "verify":
            check.add_argument("--record", required=True, action="append", metavar="FILE")
    for operation in ("list", "resolve"):
        query = operations.add_parser(operation, allow_abbrev=False)
        query.add_argument("file", help="TOML application registry")
        if operation == "resolve":
            for field in (*registry.SCOPE, "alias"):
                query.add_argument(f"--{field}", required=True, action="append", metavar=field.upper())
    args = ap.parse_args(arguments)
    if args.cmd in ("permissions", "registry", "workstation", "transport", "diagnose-mcp", "memory-history"):
        try:
            if args.cmd == "memory-history":
                from . import memory_history
                return memory_history.command(args)
            if args.cmd == "diagnose-mcp":
                from . import diagnose
                return diagnose.command(args)
            if args.cmd == "transport":
                return transport.command(args, no_links)
            if args.cmd == "workstation":
                return workstation.command(args)
            if args.cmd == "permissions":
                return permissions.command(args)
            if args.operation == "propose":
                return proposal.command(args)
            if args.operation in ("record", "verify"):
                return review.command(args)
            return registry.command(args)
        except Invalid as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    if args.cmd == "check-rendered":
        return check_rendered(args.module, sys.stdin.read())
    # The default modules/ may be absent (no modules yet); a folder named on purpose must exist.
    required = args.modules is not None
    modules = args.modules if required else DEFAULT_MODULES

    try:
        if args.cmd == "lint":
            problems = contract.lint(modules, required)
            for p in problems:
                print(p, file=sys.stderr)
            if problems:
                return 1
            print(f"lint: {len(contract.module_names(modules))} modules hold the contract")
            return 0
        loaded = load_toml(args.settings)
        if contract.lint(modules, required):
            raise Invalid("the modules break the contract; run: python -m platformctl lint")
        settings.check(loaded, modules, args.settings)
        if args.cmd == "check-settings":
            print(f"check-settings: {args.settings} is valid")
        else:
            out = os.path.normpath(args.out) if args.out else None
            if args.cmd == "catalog":
                rendered = catalog.render(args.catalog, args.inventory, loaded["cluster"]["domain"], args.format)
                if out and os.path.exists(out) and any(
                        os.path.samefile(out, p) for p in (args.catalog, args.inventory)):
                    raise Invalid("choose an output file separate from the catalog and inventory")
            else:
                rendered = values.render(loaded) if args.cmd == "values" else install.render(loaded, modules)
            if out:
                if os.path.exists(out) and os.path.samefile(out, args.settings):
                    raise Invalid(f"--out {out} is the settings file; write the output elsewhere")
                write_atomically(out, rendered)
                print(f"{args.cmd}: wrote {out}")
            else:
                sys.stdout.write(rendered)
        return 0
    except Invalid as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
