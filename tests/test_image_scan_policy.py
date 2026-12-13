"""Container image scan policy (scripts/image_scan_policy.py): fail on fixable HIGH/CRITICAL, report unfixed ones,
and never let a missing or broken report pass. Synthetic Trivy JSON; no Docker or network needed."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("image_scan_policy", ROOT / "scripts" / "image_scan_policy.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def vuln(vid, severity, pkg="openssl", installed="3.5.9", fixed="", status=None):
    v = {"VulnerabilityID": vid, "Severity": severity, "PkgName": pkg, "InstalledVersion": installed, "Title": vid}
    if fixed:
        v["FixedVersion"] = fixed
    if status:
        v["Status"] = status
    return v


def report(*vulnerabilities, target="img (debian 13.8)"):
    return {"SchemaVersion": 2, "ArtifactName": "risklens-scan/app:test", "Metadata": {"OS": {"Family": "debian", "Name": "13.8"}},
            "Results": [{"Target": target, "Class": "os-pkgs", "Vulnerabilities": list(vulnerabilities)}]}


def run(tmp_path, **reports):
    for name, body in reports.items():
        (tmp_path / f"{name}.json").write_text(body if isinstance(body, str) else json.dumps(body))
    code = policy.main([str(tmp_path), *reports])
    return code, json.loads((tmp_path / "summary.json").read_text()), (tmp_path / "summary.md").read_text()


def test_a_fixable_high_finding_fails_with_exit_2_and_is_listed(tmp_path):
    code, summary, md = run(tmp_path, app=report(vuln("CVE-1", "HIGH", fixed="3.5.10", status="fixed")))
    assert code == 2 and summary["result"] == "fail"
    assert [f["id"] for f in summary["images"]["app"]["fixable"]] == ["CVE-1"]
    assert "| HIGH | CVE-1 | openssl | 3.5.9 | 3.5.10 | fixed |" in md


def test_unfixed_findings_are_reported_without_failing(tmp_path):
    code, summary, md = run(tmp_path, db=report(vuln("CVE-2", "CRITICAL", status="affected"),
                                                vuln("CVE-3", "HIGH", status="will_not_fix"),
                                                vuln("CVE-4", "HIGH", status="fix_deferred")))
    assert code == 0 and summary["result"] == "pass"
    assert len(summary["images"]["db"]["unfixed"]) == 3 and summary["images"]["db"]["fixable"] == []
    assert "Unfixed (reported)" in md


def test_lower_severities_are_ignored_and_duplicates_across_targets_count_once(tmp_path):
    shared = vuln("CVE-5", "HIGH", fixed="2", status="fixed")
    body = report(shared, vuln("CVE-6", "MEDIUM", fixed="2", status="fixed"))
    body["Results"].append({"Target": "other layer", "Class": "os-pkgs", "Vulnerabilities": [shared]})
    code, summary, _ = run(tmp_path, app=body)
    assert code == 2 and [f["id"] for f in summary["images"]["app"]["fixable"]] == ["CVE-5"]


def test_fixed_version_without_status_counts_as_fixable(tmp_path):  # older reports have no Status field
    code, _, _ = run(tmp_path, app=report(vuln("CVE-7", "CRITICAL", fixed="1.2.3")))
    assert code == 2


def test_missing_or_broken_reports_are_errors_not_passes(tmp_path):
    (tmp_path / "app.json").write_text(json.dumps(report()))
    assert policy.main([str(tmp_path), "app", "db"]) == 1  # db.json missing: a scanner failure
    assert json.loads((tmp_path / "summary.json").read_text())["result"] == "error"
    code, summary, md = run(tmp_path, app="{not json")
    assert code == 1 and summary["errors"] and "SCANNER ERROR" in md
    code, _, _ = run(tmp_path, app={"unexpected": True})  # valid JSON, not a Trivy report
    assert code == 1


def test_a_clean_scan_passes(tmp_path):
    code, summary, _ = run(tmp_path, app=report(), db=report())
    assert code == 0 and summary["result"] == "pass"
