"""Reports for CI systems: GitHub annotations, SARIF, JUnit XML, GitLab Code Quality, and --output."""

import json

import invoices
from lxml import etree


def _bad(write, name="bad.xml"):
    """Two lines at the standard rate and no seller VAT number: BR-S-02 fails on each line."""
    conf = invoices.french(lines=[("Article", "1", "10.00", "S", "20")] * 2)
    conf["seller"] = {**conf["seller"], "vat": None}
    return write(name, invoices.xml(conf))


def _line_of(path, number):
    return path.read_text(encoding="utf-8").splitlines()[number - 1]


def test_github_annotations_point_at_the_line(lintvoice, write, monkeypatch, tmp_path):
    bad = _bad(write)
    monkeypatch.chdir(tmp_path)
    r = lintvoice("check", "--format", "github", bad, write("ok.xml", invoices.xml()), tmp_path / "nope.xml")
    assert r.code == 2
    lines = r.out.splitlines()
    (found,) = [line for line in lines if "title=BR-S-02::" in line]
    assert found.startswith("::error file=bad.xml,line=") and found.endswith("(×2 in this file)")
    number = int(found.split("line=")[1].split(",")[0])
    assert "ApplicableTradeTax" in _line_of(bad, number)
    assert "::error file=nope.xml,title=not checked::file not found" in lines
    assert not [line for line in lines if "file=ok.xml" in line]
    assert lines[-1] == "3 files checked: 1 with errors, 1 without, 1 unreadable."


def test_github_annotations_cannot_be_forged_by_a_file(lintvoice, write, monkeypatch, tmp_path):
    """A value of the checked file reaches the message of BR-FR rules: a line break in it must not start a command."""
    conf = invoices.french(billing_frame="XX\n::error title=forged::forged")
    path = write("forged.xml", invoices.xml(conf))
    monkeypatch.chdir(tmp_path)
    out = lintvoice("check", "--format", "github", path).out
    assert "forged" in out  # the value is quoted in a message
    assert not [line for line in out.splitlines() if line.startswith("::error title=forged")]


def test_sarif(lintvoice, write, monkeypatch, tmp_path):
    bad, pdf = _bad(write), write("bad.pdf", invoices.facturx_pdf(_bad(write, "inner.xml").read_bytes()))
    monkeypatch.chdir(tmp_path)
    r = lintvoice("check", "--format", "sarif", bad, pdf, tmp_path / "nope.xml")
    data = json.loads(r.out)
    assert data["version"] == "2.1.0"
    (run,) = data["runs"]
    assert run["tool"]["driver"]["name"] == "lintvoice"
    results = run["results"]
    assert {x["ruleId"] for x in results} <= {x["id"] for x in run["tool"]["driver"]["rules"]}
    in_xml = [x for x in results if x["ruleId"] == "BR-S-02" and "bad.xml" in json.dumps(x)]
    assert len(in_xml) == 2  # one result per place the rule fails
    for x in in_xml:
        (location,) = x["locations"]
        assert location["physicalLocation"]["artifactLocation"]["uri"] == "bad.xml"
        assert "ApplicableTradeTax" in _line_of(bad, location["physicalLocation"]["region"]["startLine"])
        assert location["logicalLocations"][0]["fullyQualifiedName"].startswith("/CrossIndustryInvoice/")
    in_pdf = [x for x in results if x["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "bad.pdf"]
    assert in_pdf and all("region" not in x["locations"][0]["physicalLocation"] for x in in_pdf)  # the XML is inside
    assert [x["message"]["text"] for x in results if x["ruleId"] == "not-checked"] == ["file not found"]


def test_junit(lintvoice, write, monkeypatch, tmp_path):
    bad = _bad(write)
    monkeypatch.chdir(tmp_path)
    r = lintvoice("check", "--format", "junit", bad, write("ok.xml", invoices.xml()), tmp_path / "nope.xml")
    root = etree.fromstring(r.out.encode("utf-8"))
    suite = root.find("testsuite")
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("3", "1", "1")
    cases = {c.get("name"): c for c in suite.findall("testcase")}
    assert "BR-S-02" in [f.get("type") for f in cases["bad.xml"].findall("failure")]
    assert len(cases["ok.xml"]) == 0
    assert cases["nope.xml"].find("error").get("type") == "not-checked"


def test_gitlab_code_quality(lintvoice, write, monkeypatch, tmp_path):
    bad = _bad(write)
    monkeypatch.chdir(tmp_path)
    issues = json.loads(lintvoice("check", "--format", "gitlab", bad).out)
    mine = [i for i in issues if i["check_name"] == "BR-S-02"]
    assert len(mine) == 2 and all(i["severity"] == "major" and i["location"]["path"] == "bad.xml" for i in mine)
    assert all("ApplicableTradeTax" in _line_of(bad, i["location"]["lines"]["begin"]) for i in mine)
    assert len({i["fingerprint"] for i in issues}) == len(issues)
    assert issues == json.loads(lintvoice("check", "--format", "gitlab", bad).out)  # the same from one run to the next


def test_output_writes_the_report_and_keeps_the_text_on_the_standard_output(lintvoice, write, tmp_path):
    target = tmp_path / "out" / "report.sarif"
    target.parent.mkdir()
    r = lintvoice("check", "--format", "sarif", "--output", target, _bad(write))
    assert r.code == 1
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == "2.1.0"
    assert "BR-S-02" in r.out and "1 file checked: 1 with errors, 0 without." in r.out and '"runs"' not in r.out


def test_output_that_cannot_be_written(lintvoice, write, tmp_path):
    r = lintvoice("check", "--output", tmp_path / "missing" / "report.txt", write("ok.xml", invoices.xml()))
    assert r.code == 2 and "cannot write" in r.err
