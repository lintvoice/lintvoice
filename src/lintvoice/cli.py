"""Command line: lintvoice check FILE..., lintvoice extract PDF..., lintvoice rules list|install.

Exit codes: 0 no errors, 1 errors found (with --fail-on warning: errors or warnings), 2 a file could not be read as an
invoice (for extract: a PDF holds no invoice XML, or the file to write exists and differs), 3 rule packs missing,
4 no errors found but a rule set could not run on a file (an error inside the official rule file), 130 interrupted
(Ctrl-C).
With --rule, the codes speak of the rules asked: 1 one of them fails, 4 one of them could not be checked.
XML files found while walking a directory are skipped when they are not invoices (a build.xml, a config file);
a file named on the command line must be an invoice.
"""

import argparse
import os
import sys
from pathlib import Path

from . import __version__, document, engine, formats, report, rulecheck, rulepacks

EXIT_OK, EXIT_ERRORS, EXIT_UNREADABLE, EXIT_NO_RULES, EXIT_INCOMPLETE = 0, 1, 2, 3, 4
EXIT_INTERRUPTED = 130  # 128 + SIGINT, what a shell reports for a command stopped with Ctrl-C
INVOICE_SUFFIXES = {".xml", ".pdf"}
UNEXPECTED = (
    "could not be checked: lintvoice stopped on this file with an unexpected error. "
    "Please report it: https://github.com/lintvoice/lintvoice/issues"
)


def _files(paths):
    """Yield (path, named): directories expand into their .xml and .pdf files, sorted (named=False);
    files are kept as given (named=True)."""
    for p in map(Path, paths):
        if p.is_dir():
            for f in sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in INVOICE_SUFFIXES):
                yield f, False
        else:
            yield p, True


def _rules_option(value):
    if value == "auto":
        return "auto"
    chosen = {v.strip() for v in value.split(",") if v.strip()}
    unknown = chosen - set(engine.RULE_CHOICES)
    if unknown or not chosen:
        raise argparse.ArgumentTypeError(
            f"unknown rule set {', '.join(sorted(unknown)) or '(empty)'}; choose auto or a list of: "
            + ", ".join(engine.RULE_CHOICES)
        )
    return chosen


_ENGINES = {}


def _engine(root):
    """One engine per rules folder and process: each rule set is compiled once, then reused."""
    key = str(Path(root).resolve())
    if key not in _ENGINES:
        _ENGINES[key] = engine.Engine(root)
    return _ENGINES[key]


def _use_color(stream, choice):
    """auto: colour on a terminal, unless NO_COLOR is set and not empty (https://no-color.org) or the terminal says it
    cannot show any (TERM=dumb)."""
    if choice != "auto":
        return choice == "always"
    return stream.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"


def cmd_check(args, out):
    root = rulepacks.rules_dir(args.rules_dir)
    # The text report is written when it is the format asked, or next to a report that goes to a file (--output).
    style = report.Style(_use_color(out, args.color) and (args.format == "text" or bool(args.output)))
    try:
        rulepacks.require(root)
    except rulepacks.RulesNotInstalled as e:
        print(f"lintvoice: {e}", file=sys.stderr)
        return EXIT_NO_RULES
    eng = _engine(root)
    asked = list(dict.fromkeys(r.strip().upper() for r in args.rule or ()))
    for rule in asked:
        if not any(any(rulecheck.belongs(a, rule) for a in eng.contexts(f.pack, f.path)) for f in rulecheck.RULE_FILES):
            print(f"lintvoice: no rule {rule} in the official rule files", file=sys.stderr)
            return EXIT_UNREADABLE
    results, failures, skipped, blocks = [], [], [], []
    strict = args.fail_on == "warning"  # a warning fails the run, like an error
    for path, named in _files(args.paths):
        try:
            doc = document.load(path)
            result = eng.check(doc, args.rules)
        except document.NotAnInvoiceXml as e:
            if named:
                failures.append((path, str(e)))
                blocks.append(report.text_error(path, str(e), style))
            else:
                skipped.append(path)
            continue
        except FileNotFoundError:
            failures.append((path, "file not found"))
            blocks.append(report.text_error(path, "file not found", style))
            continue
        except (document.NotAnInvoice, IsADirectoryError, PermissionError) as e:
            failures.append((path, str(e)))
            blocks.append(report.text_error(path, str(e), style))
            continue
        except Exception as e:  # a defect of ours on this file: never a traceback that a script reads as a verdict
            message = f"{UNEXPECTED} ({type(e).__name__}: {e})"
            failures.append((path, message))
            blocks.append(report.text_error(path, message, style))
            continue
        result.answers = [rulecheck.answer(eng, result, rule) for rule in asked]
        results.append(result)
        if not (args.quiet and not result.errors and not result.not_run and not (strict and result.warnings)):
            blocks.append(report.text_result(result, style, verbose=args.verbose, strict=strict))
    if not results and not failures:
        what = f"only {len(skipped)} XML file(s) that are not invoices" if skipped else "no .xml or .pdf file"
        print(f"lintvoice: {what} found in the given paths", file=sys.stderr)
        return EXIT_UNREADABLE
    if asked:  # the codes speak of the rules asked
        answers = [a.answer for r in results for a in r.answers]
        failed, incomplete = "fails" in answers or (strict and "warns" in answers), "not-checked" in answers
    else:
        failed = any(r.errors or (strict and r.warnings) for r in results)
        incomplete = any(r.not_run for r in results)
    code = EXIT_UNREADABLE if failures else EXIT_ERRORS if failed else EXIT_INCOMPLETE if incomplete else EXIT_OK
    used = [rs for r in results for rs in r.rule_sets]
    text = [report.header(used, style)]
    for b in blocks:
        text += ["", b]
    text.append("")
    if skipped:
        names = ", ".join(report.plain(s) for s in skipped[:3]) + (
            f" and {len(skipped) - 3} more" if len(skipped) > 3 else ""
        )
        text.append(
            style.dim(
                f"Skipped {len(skipped)} XML file{'s' * (len(skipped) != 1)} that {'are' if len(skipped) != 1 else 'is'} not an invoice: {names}"
            )
        )
    text.append(report.footer(results, failures, style, strict=strict))
    text = "\n".join(text)
    if args.format == "text":
        body = text
    elif args.format == "json":
        body = report.json_report(results, failures, code, skipped, args.fail_on)
    else:
        body = formats.RENDER[args.format](results, failures, strict)
    if args.output:  # the report to the file, and the text report on the standard output: a CI log stays readable
        try:
            Path(args.output).write_text(body + "\n", encoding="utf-8")
        except OSError as e:
            print(f"lintvoice: cannot write {args.output}: {e.strerror or e}", file=sys.stderr)
            return EXIT_UNREADABLE
        print(text, file=out)
    elif args.format == "github":  # annotations, then the count: the log says how the run ended
        print(body + "\n" * bool(body) + report.footer(results, failures, style, strict=strict), file=out)
    else:
        print(body, file=out)
    return code


def cmd_extract(args, out):
    """Write the XML attached to each PDF next to it (invoice.pdf: invoice.xml), or where -o says ("-": standard
    output). A file that exists with other content is kept unless --force."""
    if args.output and len(args.pdfs) > 1:
        print("lintvoice: -o takes one PDF; without it, each PDF's XML goes next to it", file=sys.stderr)
        return EXIT_UNREADABLE
    code = EXIT_OK
    for pdf in map(Path, args.pdfs):
        try:
            xml, name = document.attached_xml(pdf)
        except FileNotFoundError:
            print(f"lintvoice: {report.plain(pdf)}: file not found", file=sys.stderr)
            code = EXIT_UNREADABLE
            continue
        except (document.NotAnInvoice, IsADirectoryError, PermissionError) as e:
            print(f"lintvoice: {report.plain(pdf)}: {report.plain(e)}", file=sys.stderr)
            code = EXIT_UNREADABLE
            continue
        if args.output == "-":
            sys.stdout.flush()
            getattr(out, "buffer", sys.stdout.buffer).write(xml)
            continue
        target = Path(args.output) if args.output else pdf.with_suffix(".xml")
        if target.exists() and not args.force and target.read_bytes() != xml:
            print(
                f"lintvoice: {target} exists with other content: choose another name with -o, or --force to replace it",
                file=sys.stderr,
            )
            code = EXIT_UNREADABLE
            continue
        try:
            target.write_bytes(xml)
        except OSError as e:
            print(f"lintvoice: cannot write {target}: {e.strerror or e}", file=sys.stderr)
            code = EXIT_UNREADABLE
            continue
        print(f"Wrote {report.plain(target)} ({report.plain(name)} from {report.plain(pdf)}).", file=out)
    return code


def cmd_rules_list(args, out):
    root = rulepacks.rules_dir(args.rules_dir)
    print(f"Rule packs in {root}", file=out)
    for pack in rulepacks.PACKS.values():
        state = "installed" if rulepacks.is_installed(pack, root) else "not installed"
        print(f"  {pack.id:<11} {pack.version:<9} {state:<14} {pack.name}", file=out)
        print(f"  {'':<11} licence: {pack.licence}", file=out)
        print(f"  {'':<11} source:  {pack.source}", file=out)
    return EXIT_OK


def cmd_rules_install(args, out):
    root = rulepacks.rules_dir(args.rules_dir)
    for pack in rulepacks.PACKS.values():
        if rulepacks.is_installed(pack, root) and not args.force:
            print(f"{pack.id} {pack.version}: already installed", file=out)
            continue
        print(f"{pack.id} {pack.version}: downloading from {pack.source}", file=out)
        try:
            count = rulepacks.install(pack, root, force=args.force)
        except Exception as e:
            print(f"lintvoice: could not install {pack.id}: {e}", file=sys.stderr)
            return EXIT_NO_RULES
        print(f"{pack.id} {pack.version}: {count} files installed in {rulepacks.pack_path(pack, root)}", file=out)
    return EXIT_OK


EXAMPLES = """examples:
  lintvoice rules install                          once: download the pinned rule packs
  lintvoice check invoice.pdf                      one file
  lintvoice check invoices/ --format json          every .xml and .pdf in a folder, as JSON
  lintvoice check --fail-on warning invoice.xml    warnings fail the run too
  lintvoice check --rule BR-CO-15 invoice.pdf      the answer for one rule
  lintvoice extract invoice.pdf                    write the XML attached to the PDF
"""


def _version():
    """The version, and the rule packs it runs: a CI log should show what judged the invoice."""
    packs = ", ".join(f"{p.id} {p.version}" for p in rulepacks.PACKS.values())
    return f"lintvoice {__version__}\nrule packs: {packs}"


def parser():
    p = argparse.ArgumentParser(
        prog="lintvoice",
        description="Offline e-invoice validator: EN 16931, Factur-X, BR-FR.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=_version())
    sub = p.add_subparsers(dest="command", required=True)

    check = sub.add_parser(
        "check",
        help="check invoice files (CII or UBL XML, Factur-X PDF)",
        epilog="\n".join(line for line in EXAMPLES.splitlines() if "extract" not in line),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check.add_argument("paths", nargs="+", help="files or directories (directories: every .xml and .pdf inside)")
    check.add_argument(
        "--rules",
        type=_rules_option,
        default="auto",
        help="auto (default: EN 16931, Factur-X profile rules, BR-FR when the seller is in France) "
        "or a comma list of: " + ", ".join(engine.RULE_CHOICES),
    )
    check.add_argument(
        "--rule",
        action="append",
        metavar="ID",
        help="the answer for one business rule (BR-CO-15): it fails, finds no error, does not apply and why, or could "
        "not be checked; may be given several times",
    )
    check.add_argument(
        "--fail-on",
        choices=("error", "warning"),
        default="error",
        help="what fails the run with exit code 1: error (default), or warning (errors and warnings)",
    )
    check.add_argument(
        "--format",
        choices=("text", "json", "github", "sarif", "junit", "gitlab"),
        default="text",
        help="text (default); json; github: annotations in a GitHub Actions run; sarif: SARIF 2.1.0, for GitHub code "
        "scanning; junit: JUnit XML, one test case per file; gitlab: GitLab Code Quality",
    )
    check.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="write the report to FILE; the text report still goes to the standard output",
    )
    check.add_argument("-v", "--verbose", action="store_true", help="full messages and every location")
    check.add_argument("-q", "--quiet", action="store_true", help="only list files with errors or an incomplete check")
    check.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    check.add_argument("--rules-dir", help="where the rule packs are installed")
    check.set_defaults(func=cmd_check)

    extract = sub.add_parser(
        "extract",
        help="write the invoice XML attached to a Factur-X, ZUGFeRD or XRechnung PDF",
        description="Write the invoice XML attached to a Factur-X, ZUGFeRD or XRechnung PDF.",
    )
    extract.add_argument("pdfs", nargs="+", metavar="PDF", help="PDF files; each one's XML goes next to it")
    extract.add_argument(
        "-o", "--output", metavar="FILE", help="write to FILE instead (one PDF; - for standard output)"
    )
    extract.add_argument("--force", action="store_true", help="replace a file that exists with other content")
    extract.set_defaults(func=cmd_extract)

    rules = sub.add_parser("rules", help="list or install the rule packs")
    rules_sub = rules.add_subparsers(dest="rules_command", required=True)
    lst = rules_sub.add_parser("list", help="show the pinned rule packs and whether they are installed")
    lst.add_argument("--rules-dir")
    lst.set_defaults(func=cmd_rules_list)
    inst = rules_sub.add_parser("install", help="download the pinned rule packs (once; checks are offline after)")
    inst.add_argument("--rules-dir")
    inst.add_argument("--force", action="store_true", help="download again even if installed")
    inst.set_defaults(func=cmd_rules_install)
    return p


def _utf8_when_not_a_terminal():
    """Reports carry ✓ ✗ · and the French rule messages. A pipe or a file gets UTF-8 on every platform: on Windows,
    Python would use the ANSI code page (cp1252), which cannot encode ✓. Python itself makes UTF-8 the default from
    3.15 (PEP 686). A terminal keeps Python's own handling."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def main(argv=None, out=None):
    _utf8_when_not_a_terminal()
    args = parser().parse_args(argv)
    try:
        return args.func(args, out or sys.stdout)
    except KeyboardInterrupt:  # Ctrl-C: stop at once, with the shell's own code and no traceback
        print("lintvoice: interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
