"""Container image scan policy (Phase 7): evaluates Trivy JSON reports written by scripts/image_scan.sh.

    python3 scripts/image_scan_policy.py <report-dir> app db

Policy (the Phase 7 spec names no scanner or severity policy, so this is the chosen default):
- FAIL (exit 2) when any HIGH or CRITICAL vulnerability has a fix available (Trivy status "fixed", i.e. a
  fixed version exists for the installed package).
- REPORT, without failing, HIGH or CRITICAL vulnerabilities that have no fix yet (affected, will_not_fix,
  fix_deferred, end_of_life, ...), listed separately.
- ERROR (exit 1) when a report is missing, unreadable or not a Trivy report, so a scanner or database
  failure can never pass as "no findings".

Writes summary.md (readable) and summary.json next to the reports. Standard library only.
"""

import json
import sys
from pathlib import Path

SEVERITIES = ("CRITICAL", "HIGH")


def fixable(vulnerability: dict) -> bool:
    status = vulnerability.get("Status")
    return status == "fixed" if status else bool(vulnerability.get("FixedVersion"))


def findings(report: dict) -> list[dict]:
    """HIGH/CRITICAL vulnerabilities, one entry per (package, installed version, vulnerability) across targets."""
    seen, out = set(), []
    for result in report.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            if v.get("Severity") not in SEVERITIES:
                continue
            key = (v.get("PkgName"), v.get("InstalledVersion"), v.get("VulnerabilityID"))
            if key in seen:
                continue
            seen.add(key)
            out.append({"id": v.get("VulnerabilityID"), "severity": v["Severity"], "package": v.get("PkgName"),
                        "installed": v.get("InstalledVersion"), "fixed": v.get("FixedVersion") or None,
                        "status": v.get("Status") or ("fixed" if v.get("FixedVersion") else "affected"),
                        "target": result.get("Target"), "class": result.get("Class"), "title": v.get("Title") or "",
                        "fixable": fixable(v)})
    return sorted(out, key=lambda f: (not f["fixable"], SEVERITIES.index(f["severity"]), f["package"] or "", f["id"]))


def evaluate(directory: Path, names: list[str]) -> tuple[int, dict]:
    summary, errors = {"images": {}}, []
    for name in names:
        path = directory / f"{name}.json"
        try:
            report = json.loads(path.read_text())
            if report.get("SchemaVersion") is None or "ArtifactName" not in report:
                raise ValueError("not a Trivy report")
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {type(error).__name__}: {error}")
            continue
        found = findings(report)
        summary["images"][name] = {
            "artifact": report["ArtifactName"],
            "os": (report.get("Metadata") or {}).get("OS"),
            "fixable": [f for f in found if f["fixable"]],
            "unfixed": [f for f in found if not f["fixable"]],
        }
    summary["errors"] = errors
    failing = sum(len(i["fixable"]) for i in summary["images"].values())
    summary["result"] = "error" if errors else ("fail" if failing else "pass")
    return (1 if errors else 2 if failing else 0), summary


def markdown(summary: dict) -> str:
    lines = ["# Container image scan", "",
             "Policy: fail on fixable HIGH/CRITICAL; unfixed HIGH/CRITICAL are reported, not failed.", "",
             f"**Result: {summary['result'].upper()}**", ""]
    for error in summary["errors"]:
        lines.append(f"- SCANNER ERROR: {error}")
    lines += ["| Image | Artifact | OS | Fixable HIGH/CRITICAL (fail) | Unfixed HIGH/CRITICAL (report) |",
              "|---|---|---|---|---|"]
    for name, image in summary["images"].items():
        os_ = image["os"] or {}
        lines.append(f"| {name} | `{image['artifact']}` | {os_.get('Family', '?')} {os_.get('Name', '')} | "
                     f"{len(image['fixable'])} | {len(image['unfixed'])} |")
    for name, image in summary["images"].items():
        for label, rows in (("Fixable (policy failure)", image["fixable"]), ("Unfixed (reported)", image["unfixed"])):
            if not rows:
                continue
            lines += ["", f"## {name}: {label}", "", "| Severity | Vulnerability | Package | Installed | Fixed | Status | Where |",
                      "|---|---|---|---|---|---|---|"]
            lines += [f"| {f['severity']} | {f['id']} | {f['package']} | {f['installed']} | {f['fixed'] or '—'} | "
                      f"{f['status']} | {f['target']} |" for f in rows]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        print(__doc__, file=sys.stderr)
        return 1
    directory, names = Path(args[0]), args[1:]
    code, summary = evaluate(directory, names)
    (directory / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (directory / "summary.md").write_text(markdown(summary))
    for name, image in summary["images"].items():
        print(f"{name}: {len(image['fixable'])} fixable HIGH/CRITICAL, {len(image['unfixed'])} unfixed HIGH/CRITICAL")
    for error in summary["errors"]:
        print(f"SCANNER ERROR: {error}", file=sys.stderr)
    print(f"policy result: {summary['result']} (exit {code})")
    return code


if __name__ == "__main__":
    sys.exit(main())
