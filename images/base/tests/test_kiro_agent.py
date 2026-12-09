"""Boundary tests for the quark8s Kiro agent's shell `deny` rules (seed/kiro-agent-quark8s.json).

Kiro itself isn't run here (it needs a login). `denied` follows Kiro's documented matching
(kiro.dev/docs/permissions): `*` matches any sequence, no other wildcards, and Kiro splits
compound commands (`;`, `&&`, `||`, `|`) and checks each part on its own.
"""

import json
import re
import unittest
from pathlib import Path

AGENT = json.loads(
    (
        Path(__file__).resolve().parents[1] / "agents-rootfs/usr/share/workspace/seed/kiro-agent-quark8s.json"
    ).read_text()
)
DENY = [
    re.compile("".join(".*" if p == "*" else re.escape(p) for p in re.split(r"(\*)", g)))
    for r in AGENT["permissions"]["rules"]
    if r["capability"] == "shell" and r["effect"] == "deny"
    for g in r["match"]
]


def denied(command: str) -> bool:
    return any(p.fullmatch(command) for p in DENY)


class DenyRules(unittest.TestCase):
    def test_destructive_commands_denied(self):
        for cmd in [
            "rm -rf build",
            "rm -Rf build",
            "rm --recursive build",
            "rm build -rf",
            "find . -name '*.o' -delete",
            "find . -exec rm {} +",
            "git push --force",
            "git push origin main --force-with-lease",
            "git push -f origin main",
            "git push origin +main",
            "git push origin :old-branch",
            "git push origin --delete old-branch",
            "git -C repo push --force",
            "git reset --hard HEAD~1",
            "git checkout .",
            "git clean -fdx",
            "gh pr merge 56 --squash",
            "gh api -X DELETE repos/o/r",
            "gh api repos/o/r/issues -f title=x",
            "kubectl delete pod x",
            "kubectl -n ns delete pod x",
            "kubectl --context eks-quark8s-1 apply -f x.yaml",
            "helm -n ns upgrade x chart",
            "terraform -chdir=infra apply",
            "terraform apply -auto-approve",
            "sudo true",
            "just wake yes",
        ]:
            with self.subTest(cmd=cmd):
                self.assertTrue(denied(cmd))

    def test_everyday_commands_run(self):
        for cmd in [
            "rm build.log",
            "git status",
            "git push",
            "git push origin feature",
            "git push -u origin feature",
            "git checkout main",
            "gh pr view 56",
            "gh api repos/o/r/pulls",
            "kubectl get pods -n ns",
            "kubectl -n ns logs deploy/x",
            "helm list -A",
            "terraform plan",
            "terraform fmt -check -recursive infra/terraform",
            "go test ./...",
            "aws s3 rm s3://b/k",
        ]:
            with self.subTest(cmd=cmd):
                self.assertFalse(denied(cmd))


if __name__ == "__main__":
    unittest.main()
