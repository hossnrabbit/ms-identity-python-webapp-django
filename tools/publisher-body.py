"""Fill the repository PR template; run only from the trusted base checkout."""

import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    env = os.environ
    plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    def git(*args):
        return subprocess.check_output(("git",) + args).decode().split()
    head, files = git("rev-parse", "HEAD")[0], git("diff", "--name-only", "HEAD^", "HEAD")
    source = [path for path in files if path != "requirements.txt"]
    audit = plan["audit"][-1]
    template = Path(".github/PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    replacements = [
        ("* ...", f"* Update `ms-identity-python` from {plan['current']['version']} to {plan['target']['version']}"
         f" ([release]({plan['target']['release']})). MSAL Python stays managed by the helper and resolved to "
         f"{audit['resolved'].get('msal', 'an unknown version')}. Evidence: "
         f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}."),
        ("[ ] No", "[x] No"),
        ("[ ] Other... Please describe:", "[x] Other: dependency maintenance"),
        ("git clone [repo-address]", f"git clone https://github.com/{env['GITHUB_REPOSITORY']}.git"),
        ("cd [repo-name]", f"cd {env['GITHUB_REPOSITORY'].split('/')[1]}"),
        ("git checkout [branch-name]", f"git checkout {head}"),
        ("npm install", "python -m pip install -r requirements.txt"),
        ("```\n```", "```\npython manage.py check\npython manage.py test tests\n```"),
        ("* ...", "* Source files changed by the AI implementer: " +
         (", ".join("`" + path + "`" for path in source) or "none; the dependency-only candidate passed") +
         ".\n* The exact head passes PR CI."),
    ]
    for old, new in replacements:
        if old not in template:
            raise ValueError(f"PR template changed: missing {old!r}")
        template = template.replace(old, new, 1)
    print(template.rstrip())
    print(f"\nHead: `{head}`. Build, offline tests and advisory comparison passed on every CI Python. "
          "Protected live sign-in: NOT RUN by the updater. Human review required.")


if __name__ == "__main__":
    main()
