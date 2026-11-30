"""Reports for CI systems: GitHub annotations, SARIF 2.1.0, JUnit XML and GitLab Code Quality.

Each takes the results (files checked), the failures (files that could not be read, as (path, message)) and strict
(--fail-on warning). A finding gets a line of the XML file when its location can be followed there; an invoice read
from a PDF has no line, since its XML sits inside the PDF.
"""

import contextlib
import hashlib
import json
import re
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from lxml import etree

from . import __version__
from .report import group, plain

_STEP = re.compile(r"([A-Za-z0-9_.-]+)(?:\[(\d+)\])?")


def _path(path):
    """The file as a CI system names it: relative to the working directory when it is inside, with forward slashes."""
    path = Path(path)
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


class Lines:
    """Source lines for one result: line(location) for '/Invoice/InvoiceLine[2]/Price' or 'line 12', else None."""

    def __init__(self, result):
        self.root = None
        if not result.document.from_pdf:
            with contextlib.suppress(etree.XMLSyntaxError):
                self.root = etree.fromstring(result.document.xml)

    def line(self, location):
        if location and location.startswith("line "):  # a schema error
            return int(location[5:]) if self.root is not None and location[5:].isdigit() else None
        if self.root is None or not location or not location.startswith("/"):
            return None
        steps = location.split("/")[1:]
        node = self.root
        for i, step in enumerate(steps):
            m = _STEP.fullmatch(step)
            if not m:  # an attribute or a text node: the element that holds it
                break
            name, index = m.group(1), int(m.group(2) or 1)
            if i == 0:
                if etree.QName(node).localname != name:
                    return None
                continue
            same = [c for c in node if isinstance(c.tag, str) and etree.QName(c).localname == name]
            if len(same) < index:
                return None
            node = same[index - 1]
        return node.sourceline


def _findings(results, strict):
    """(result, group, lines) for each rule that failed in each file; warnings too, with their severity."""
    for r in results:
        lines = Lines(r)
        for g in group(r.findings):
            yield r, g, lines


def _first(g):
    """A group's first message and its first location."""
    message, locations = next(iter(g.messages.items()))
    return message, next((loc for loc in locations if loc), "")


# --- GitHub Actions: workflow commands, shown as annotations on the run and on the pull request's files -------------


def _data(text):
    return plain(text).replace("%", "%25")


def _property(text):
    return _data(text).replace(":", "%3A").replace(",", "%2C")


def github(results, failures, strict=False):
    """One annotation per rule and file (GitHub shows at most 10 errors and 10 warnings per step), at the first
    place the rule fails. Text from the checked file is written with plain(): it can never start a command."""
    out = []
    for r, g, lines in _findings(results, strict):
        message, location = _first(g)
        line = lines.line(location)
        kind = "error" if g.severity == "error" or strict else "warning"
        where = f"file={_property(_path(r.document.path))}" + (f",line={line}" if line else "")
        more = f" (×{g.count} in this file)" if g.count > 1 else ""
        out.append(f"::{kind} {where},title={_property(g.rule)}::{_data(message)}{more}")
    for r in results:
        for n in r.not_run:
            out.append(
                f"::warning file={_property(_path(r.document.path))},title=incomplete check::"
                f"{_data(n.name)} could not run on this file: its official rule file stopped with an error."
            )
    for path, message in failures:
        out.append(f"::error file={_property(_path(path))},title=not checked::{_data(message)}")
    return "\n".join(out)


# --- SARIF 2.1.0: GitHub code scanning and other viewers ------------------------------------------------------------


def sarif(results, failures, strict=False):
    rules, found = {}, []
    for r in results:
        lines = Lines(r)
        for f in r.findings:
            level = "error" if f.severity == "error" else "warning"
            rules.setdefault(f.rule, {"id": f.rule, "defaultConfiguration": {"level": level}})
            line = lines.line(f.location)
            physical = {"artifactLocation": {"uri": _path(r.document.path)}}
            if line:
                physical["region"] = {"startLine": line}
            location = {"physicalLocation": physical}
            if f.location:
                location["logicalLocations"] = [{"fullyQualifiedName": f.location}]
            found.append({"ruleId": f.rule, "level": level, "message": {"text": f.message}, "locations": [location]})
    for path, message in failures:
        rules.setdefault("not-checked", {"id": "not-checked", "defaultConfiguration": {"level": "error"}})
        found.append(
            {
                "ruleId": "not-checked",
                "level": "error",
                "message": {"text": message},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": _path(path)}}}],
            }
        )
    driver = {
        "name": "lintvoice",
        "version": __version__,
        "informationUri": "https://lintvoice.com",
        "rules": list(rules.values()),
    }
    return json.dumps(
        {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [{"tool": {"driver": driver}, "results": found}],
        },
        indent=2,
        ensure_ascii=False,
    )


# --- JUnit XML: one test case per file -------------------------------------------------------------------------------

_XML_UNSAFE = re.compile("[^\u0009\u000a\u000d -퟿-�\U00010000-\U0010ffff]")


def _xml(text):
    return _XML_UNSAFE.sub("�", str(text))


def junit(results, failures, strict=False):
    cases, failed, errored = [], 0, 0
    for r in results:
        body = []
        for g in group(r.findings):
            if g.severity != "error" and not strict:
                continue
            message, _ = _first(g)
            text = "\n".join(f"{m}" + "".join(f"\n  at {loc}" for loc in locs if loc) for m, locs in g.messages.items())
            body.append(
                f"      <failure type={quoteattr(_xml(g.rule))} message={quoteattr(_xml(f'{g.rule} ×{g.count}: {message}'))}>"
                f"{escape(_xml(text))}</failure>"
            )
        if not body:
            for n in r.not_run:
                body.append(
                    f'      <error type="incomplete" message={quoteattr(_xml(n.name + " could not run on this file"))}>'
                    f"{escape(_xml(n.error))}</error>"
                )
        failed += any("<failure" in b for b in body)
        errored += bool(body) and not any("<failure" in b for b in body)
        cases.append((r.document.path, body))
    for path, message in failures:
        errored += 1
        cases.append((path, [f'      <error type="not-checked" message={quoteattr(_xml(message))}/>']))
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuites name="lintvoice" tests="{len(cases)}" failures="{failed}" errors="{errored}">',
        f'  <testsuite name="lintvoice {__version__}" tests="{len(cases)}" failures="{failed}" errors="{errored}">',
    ]
    for path, body in cases:
        name = quoteattr(_xml(_path(path)))
        out += (
            [f'    <testcase classname="lintvoice" name={name}>', *body, "    </testcase>"]
            if body
            else [f'    <testcase classname="lintvoice" name={name}/>']
        )
    return "\n".join([*out, "  </testsuite>", "</testsuites>"])


# --- GitLab Code Quality: a JSON array, shown in merge requests ------------------------------------------------------


def gitlab(results, failures, strict=False):
    issues = []
    for r in results:
        lines, path = Lines(r), _path(r.document.path)
        for f in r.findings:
            issues.append(
                {
                    "description": f"{f.rule}: {f.message}",
                    "check_name": f.rule,
                    "fingerprint": hashlib.sha256(
                        "\0".join((path, f.rule, f.message, f.location)).encode("utf-8")
                    ).hexdigest(),
                    "severity": "major" if f.severity == "error" or strict else "minor",
                    "location": {"path": path, "lines": {"begin": lines.line(f.location) or 1}},
                }
            )
    for path, message in failures:
        path = _path(path)
        issues.append(
            {
                "description": f"not checked: {message}",
                "check_name": "not-checked",
                "fingerprint": hashlib.sha256(f"{path}\0not-checked\0{message}".encode()).hexdigest(),
                "severity": "blocker",
                "location": {"path": path, "lines": {"begin": 1}},
            }
        )
    return json.dumps(issues, indent=2, ensure_ascii=False)


RENDER = {"github": github, "sarif": sarif, "junit": junit, "gitlab": gitlab}
