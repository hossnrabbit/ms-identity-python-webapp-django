"""Select an upgrade whose production dependencies add no advisories to the base."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from tools import maintenance as m


PIP_AUDIT = ("pipx", "run", "--spec", "pip-audit==2.10.1", "pip-audit")
HELPER = "ms-identity-python"


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def without_tokens():
    return {k: v for k, v in os.environ.items()
            if k not in ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN")}


def findings(raw, exit_code, installed):
    """Return {package: [advisory alias sets]}, or reject incomplete evidence."""
    try:
        rows = json.loads(raw)["dependencies"]
        names = [normalize(row["name"]) for row in rows]
        m.require(names and sorted(names) == sorted(installed), "audit does not cover the installation")
        result = {}
        for name, row in zip(names, rows):
            if "skip_reason" in row:
                # The helper is distributed only from GitHub and has no PyPI
                # advisory feed. No other package may go unaudited.
                m.require(name == HELPER, "audit skipped " + name)
                continue
            for vuln in row["vulns"]:
                m.require(isinstance(vuln["id"], str) and vuln["id"], "invalid advisory")
                result.setdefault(name, []).append({vuln["id"], *vuln["aliases"]})
    except (ValueError, KeyError, TypeError):
        raise m.Blocked("invalid or missing audit evidence")
    m.require(exit_code == int(bool(result)), "audit exit code contradicts its findings")
    return result


def compare(base, candidate):
    """Advisory severity comes from one feed, so a worse package has a new advisory."""
    new = [{"package": name, "advisory": min(ids)} for name, rows in candidate.items()
           for ids in rows if not any(ids & known for known in base.get(name, []))]
    return sorted(new, key=lambda row: (row["package"], row["advisory"]))


def scan(requirements):
    with tempfile.TemporaryDirectory() as directory:
        manifest, target = Path(directory, "requirements.txt"), Path(directory, "site")
        manifest.write_text(requirements, encoding="utf-8")
        install = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--target", str(target), "-r", str(manifest)], env=without_tokens(), timeout=600)
        m.require(install.returncode == 0, "dependencies cannot be installed for the audit")
        installed = {}
        for info in target.glob("*.dist-info"):
            name, version = info.name[:-len(".dist-info")].rsplit("-", 1)
            installed[normalize(name)] = version
        audit = subprocess.run([*PIP_AUDIT, "--path", str(target), "--format", "json",
                                "--progress-spinner", "off"],
                               stdout=subprocess.PIPE, env=without_tokens(), timeout=600)
        return findings(audit.stdout, audit.returncode, installed), installed


def delta(base_requirements, requirements):
    before, _ = scan(base_requirements)
    after, resolved = scan(requirements)
    return {"python": "{}.{}".format(*sys.version_info[:2]), "resolved": resolved,
            "baseline_findings": sum(map(len, before.values())),
            "candidate_findings": sum(map(len, after.values())), "new": compare(before, after)}


def select(repo, base):
    """Plan the latest release, or the next earlier upgrade if it regresses the audit."""
    rejected, history = None, []
    for _ in range(2):
        plan = m.plan_update(repo, base, rejected)
        if plan["status"] == "update":
            original = m.base_text(base)
            result = delta(original, m.candidate(plan, original))
            history.append(dict(result, version=plan["target"]["version"]))
            if result["new"]:
                rejected = plan["target"]["version"]
                plan.update(status="blocked", reason="candidate introduces production advisories")
        if history:
            plan["audit"] = history
        if plan["status"] != "blocked" or rejected is None:
            break
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("select", "compare"):
        sub = subs.add_parser(action)
        sub.add_argument("--base", default=os.environ.get("GITHUB_SHA"))
        sub.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        if args.action == "select":
            result = select(os.environ["GITHUB_REPOSITORY"], args.base)
            failed = result["status"] == "blocked"
            print("{}: {}".format(result["status"], result["reason"]))
            m.action_output("ready", result["status"] == "update")
        else:
            result = delta(m.base_text(args.base), Path(m.MANIFEST).read_text(encoding="utf-8"))
            failed = bool(result["new"])
            print("Python {python}: {baseline_findings} base advisories, "
                  "{candidate_findings} candidate advisories, new: {new}".format(**result))
    except (m.Blocked, KeyError, OSError, subprocess.TimeoutExpired) as exc:
        print("Blocked: {}".format(exc), file=sys.stderr)
        return 1
    Path(args.output).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
