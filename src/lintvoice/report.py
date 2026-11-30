"""Turn results into a readable verdict (grouped by rule) or JSON."""

import json
import re
import textwrap
from dataclasses import dataclass

from . import __version__, explain, rulecheck

# The JSON report's shape. It grows by additions within one number; a field that is renamed, removed or changes
# meaning raises it.
FORMAT_VERSION = 1

# Schema errors come last: a missing element often shows up as a confusing "element not expected".
LAYER_ORDER = {"en16931": 0, "factur-x": 1, "br-fr": 2, "extended-ctc-fr": 3, "xsd": 4}
SEVERITY_ORDER = {"error": 0, "warning": 1}

# Control characters: C0 (line breaks and the escape character among them), DEL and C1.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def plain(text):
    """Text that comes from a checked file (a value, an attached file's name, the file's own name), safe to print: a
    control character is written as its code, like \\x1b. An escape sequence could redraw the terminal, and a line
    break could forge a line of the report, or a workflow command in a CI log."""
    return _CONTROL.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), str(text))


@dataclass
class Group:
    rule: str
    severity: str
    rule_set: str
    messages: dict  # message -> list of locations, in order of appearance

    @property
    def count(self):
        return sum(len(v) for v in self.messages.values())


def group(findings):
    groups = {}
    for f in findings:
        g = groups.setdefault((f.rule, f.severity), Group(f.rule, f.severity, f.rule_set, {}))
        g.messages.setdefault(f.message, []).append(f.location)
    return sorted(groups.values(), key=lambda g: (SEVERITY_ORDER[g.severity], LAYER_ORDER.get(g.rule_set, 9), g.rule))


class Style:
    def __init__(self, color):
        self.color = color

    def _c(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def red(self, t):
        return self._c("31", t)

    def green(self, t):
        return self._c("32", t)

    def yellow(self, t):
        return self._c("33", t)

    def bold(self, t):
        return self._c("1", t)

    def dim(self, t):
        return self._c("2", t)


def _summary(result):
    errors, warnings = len(result.errors), len(result.warnings)
    rules = len({f.rule for f in result.errors})
    if not errors and not warnings:
        return "No errors in the rules that ran." if result.not_run else "No errors."
    parts = []
    if errors:
        parts.append(f"{errors} error{'s' * (errors != 1)} in {rules} rule{'s' * (rules != 1)}")
    if warnings:
        parts.append(f"{warnings} warning{'s' * (warnings != 1)}")
    return ", ".join(parts) + "."


ANSWER_TEXT = {
    "fails": "fails",
    "warns": "gives a warning",
    "no-error": "no error found",
    "does-not-apply": "does not apply",
    "not-checked": "could not be checked: its rule set stopped with an error",
}
REASON_TEXT = {
    "seller-not-in-france": "the seller is not in France, so the French rules do not run",
    "other-syntax": "the rule exists only for the other syntax (CII or UBL)",
    "other-profile": "the rule is for another invoice profile",
    "not-in-invoice": "the invoice does not hold what the rule checks",
}


def _answer_line(a):
    return f"{a.rule}: {ANSWER_TEXT[a.answer]}" + (f" ({REASON_TEXT[a.reason]})" if a.reason else "")


def _mine(result, rule_id):
    return any(rulecheck.belongs(rule_id, a.rule) for a in result.answers)


def _values(result):
    """The invoice's values, read once per result; None when they cannot be read."""
    try:
        return explain.read(result.document.xml, result.document.syntax)
    except Exception:  # the values are an aid: a file the rules could check never fails for them
        return None


def computation_line(calc):
    """'1025.00 (BT-109) + 205.00 (BT-110) = 1230.00; the invoice states 1231.00 (BT-112), a gap of 1.00'; for a VAT
    breakdown, 'At the rate 20 % (S): 1025.00 (BT-116) × 20 % (BT-119) = 205.00; …'."""
    if not calc["parts"]:  # nothing to add up: no line, allowance or charge at all
        terms = "nothing to add up"
    elif len(calc["parts"]) > 6:
        terms = f"sum of {len(calc['parts'])} {calc['parts'][0][2]}"
    else:
        terms = " ".join(
            f"{'' if i == 0 and sign == '+' else sign + ' '}{v}{' %' if sign == '×' else ''} ({bt})"
            for i, (sign, v, bt) in enumerate(calc["parts"])
        )
    group = calc.get("group")
    at = f"At the rate {group.get('BT-119', '')} % ({group.get('BT-118', '')}): " if group else ""
    return (
        f"{at}{terms} = {calc['expected']}; the invoice states {calc['stated']} ({calc['result']}), "
        f"a gap of {calc['gap']}"
    )


def text_result(result, style, verbose=False, width=100, strict=False):
    """strict: warnings fail the file too (--fail-on warning)."""
    doc = result.document
    values = _values(result)
    asked = result.answers
    listed = [f for f in result.findings if _mine(result, f.rule)] if asked else result.findings
    if asked:  # the rules asked first; the rest in one line
        answers = {a.answer for a in asked}
        bad, unsure = "fails" in answers or (strict and "warns" in answers), "not-checked" in answers
    else:
        bad, unsure = bool(result.errors or (strict and result.warnings)), bool(result.not_run)
    mark = style.red("✗") if bad else style.yellow("!") if unsure else style.green("✓")
    lines = [f"{mark} {style.bold(plain(doc.path))}", f"  {plain(doc.label)}"]
    lines += [f"  {style.dim(plain(n))}" for n in result.notes]
    for n in result.not_run:
        lines += textwrap.wrap(
            f"{n.name} could not run on this file: its official rule file stopped with an error, "
            "so this check is incomplete. The other rule sets ran.",
            width=width,
            initial_indent=f"  {style.yellow('!')} ",
            subsequent_indent="    ",
        )
        shown = n.error if verbose or len(n.error) <= 220 else n.error[:217] + "…"
        lines += textwrap.wrap(f"Error: {plain(shown)}", width=width, initial_indent="    ", subsequent_indent="    ")
    if asked:
        lines += [f"  {_answer_line(a)}" for a in asked]
    else:
        lines.append(f"  {_summary(result)}")
    indent = " " * 4
    for g in group(listed):
        sev = style.red("error  ") if g.severity == "error" else style.yellow("warning")
        lines.append("")
        lines.append(f"  {sev} {style.bold(g.rule)}  ×{g.count}")
        calc = explain.computation(g.rule, values) if values else None
        if calc:
            lines += textwrap.wrap(
                plain(computation_line(calc)), width=width, initial_indent=indent, subsequent_indent=indent
            )
        for message, locations in g.messages.items():
            shown = message if verbose or len(message) <= 220 else message[:217] + "…"
            prefix = f"{indent}×{len(locations)} " if len(g.messages) > 1 else indent
            lines += textwrap.wrap(
                plain(shown), width=width, initial_indent=prefix, subsequent_indent=" " * len(prefix)
            ) or [prefix]
            locs = [loc for loc in locations if loc]
            if locs:
                more = "" if verbose or len(locs) == 1 else style.dim(f" (+{len(locs) - 1} more)")
                for loc in locs if verbose else locs[:1]:
                    lines.append(f"{' ' * len(prefix)}{style.dim('at ' + plain(loc))}{more if loc == locs[0] else ''}")
    if asked:
        others = {f.rule for f in result.errors if not _mine(result, f.rule)}
        lines.append("")
        lines.append(
            style.dim(
                f"  Other rules: errors in {len(others)} rule{'s' * (len(others) != 1)} (run without --rule to see them)."
                if others
                else "  Other rules: no errors."
            )
        )
    return "\n".join(lines)


def text_error(path, message, style):
    return f"{style.red('!')} {style.bold(plain(path))}\n  {plain(message)}"


def header(rule_sets, style):
    names = ", ".join(dict.fromkeys(rs.name for rs in rule_sets if rs.kind != "xsd"))
    return style.dim(f"lintvoice {__version__} · {names}") if names else style.dim(f"lintvoice {__version__}")


def footer(results, failures, style, strict=False):
    """strict (--fail-on warning): files with warnings and no error are counted apart, and the line says that they
    fail the run."""
    total = len(results) + len(failures)
    bad = sum(1 for r in results if r.errors)
    warned = sum(1 for r in results if strict and r.warnings and not r.errors)
    incomplete = sum(1 for r in results if r.not_run and not r.errors and not (strict and r.warnings))
    parts = [f"{total} file{'s' * (total != 1)} checked", f"{bad} with errors"]
    if strict:
        parts.append(f"{warned} with warnings only")
    if incomplete:
        parts.append(f"{incomplete} incomplete")
    parts.append(f"{len(results) - bad - warned - incomplete} without")
    if failures:
        parts.append(f"{len(failures)} unreadable")
    line = ": ".join([parts[0], ", ".join(parts[1:])]) + "."
    if warned:
        line += " Warnings fail this run (--fail-on warning)."
    return style.bold(line)


def json_report(results, failures, exit_code, skipped=(), fail_on="error"):
    files, strict = [], fail_on == "warning"
    for r in results:
        d = r.document
        values = _values(r)
        files.append(
            {
                "path": str(d.path),
                # "warnings" only with --fail-on warning: without it, a file with warnings and no error is "ok"
                "status": "errors"
                if r.errors
                else "warnings"
                if strict and r.warnings
                else "incomplete"
                if r.not_run
                else "ok",
                "document": {
                    "syntax": d.syntax,
                    "profile": d.profile,
                    "specification_id": d.specification_id,
                    "source": d.source,
                    "seller_country": d.seller_country,
                },
                "rule_sets": [{"id": rs.id, "name": rs.name} for rs in r.rule_sets],
                "notes": r.notes,
                "not_run": [{"rule_set": n.rule_set, "name": n.name, "error": n.error} for n in r.not_run],
                "summary": {
                    "errors": len(r.errors),
                    "warnings": len(r.warnings),
                    "rules_failed": len({f.rule for f in r.errors}),
                },
                "findings": [
                    {
                        "rule": g.rule,
                        "severity": g.severity,
                        "rule_set": g.rule_set,
                        "count": g.count,
                        "messages": [{"message": m, "locations": locs} for m, locs in g.messages.items()],
                        **({"computation": c} if values and (c := explain.computation(g.rule, values)) else {}),
                    }
                    for g in group(r.findings)
                ],
                # what the invoice says (business terms, lines, notes): to show an error with the invoice's values
                "values": values,
                # with --rule: each rule asked, its answer and, when it does not apply, why
                **({"rules": [vars(a) for a in r.answers]} if r.answers else {}),
            }
        )
    for path, message in failures:
        files.append({"path": str(path), "status": "unreadable", "error": message})
    return json.dumps(
        {
            "format_version": FORMAT_VERSION,
            "lintvoice": __version__,
            "exit_code": exit_code,
            "fail_on": fail_on,  # "warning": a file with warnings and no error also gives exit code 1
            "files": files,
            "skipped": [str(s) for s in skipped],
        },
        indent=2,
        ensure_ascii=False,
    )
