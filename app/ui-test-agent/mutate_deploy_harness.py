"""Mutation check for the install path: every mutant must turn test_deploy_harness red.

Each mutant runs in a fresh temp copy of the files the tests read, with bytecode off (-B and
PYTHONDONTWRITEBYTECODE=1), so a stale .pyc cannot serve the original code. A mutation text that is not found exactly
once is an error, and so is a red baseline. Prints the tests that killed each mutant.

Run from anywhere:  python3 -B app/ui-test-agent/mutate_deploy_harness.py
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
# What the tests read: the scripts under test, their spec, every file the region scan reads, and aws-targets.json.
COPY = ["app/ui-test-agent/*.py", "app/ui-test-agent/deploy_harness_spec.json", "app/ui-test-agent/deploy.sh",
        "agentcore/scripts/*.py", "agentcore/aws-targets.json"]

DH, SH, SPEC, TEST, INVOKE = ("app/ui-test-agent/deploy_harness.py", "app/ui-test-agent/deploy.sh",
                              "app/ui-test-agent/deploy_harness_spec.json", "app/ui-test-agent/test_deploy_harness.py",
                              "app/ui-test-agent/invoke.py")
M = {
    # deploy_harness.py: the wait
    "FAILED check dropped": (DH, '        if status in STATUS["failed"]:\n', "        if False:\n"),
    "timeout shortened in code": (DH, '    deadline = start + POLL["timeoutSeconds"]\n', "    deadline = start + 60\n"),
    "exit 0 on timeout": (DH, '            return EXIT["timeout"], h\n', '            return EXIT["ready"], h\n'),
    "no sleep between polls": (DH, '        sleep(min(POLL["intervalSeconds"], deadline - now))\n', "        pass\n"),
    "last sleep not cut to the deadline": (DH, 'sleep(min(POLL["intervalSeconds"], deadline - now))',
                                           'sleep(POLL["intervalSeconds"])'),
    "unknown status taken as READY": (DH, '        if status == STATUS["ready"]:\n',
                                      '        if status == STATUS["ready"] or (status and status not in STATUS["enum"]):\n'),
    "AWS error exits 0": (DH, '        return EXIT["awsError"]\n', '        return EXIT["ready"]\n'),
    "__main__ drops the exit code": (DH, "    sys.exit(main())\n", "    main()\n"),
    # deploy_harness.py: an existing harness
    "re-create when the harness exists": (DH, "    if existing is None:\n", "    if True:\n"),
    "first ListHarnesses page only": (DH, '        token = resp.get("nextToken")\n', "        token = None\n"),
    # deploy_harness.py: inputs and region
    "hard-coded default region": (DH, 'ap.add_argument("--region", default=target_region(),',
                                  'ap.add_argument("--region", default="us-east-1",'),
    "explicit --region ignored": (DH, 'client = boto3.client("bedrock-agentcore-control", region_name=args.region)',
                                  'client = boto3.client("bedrock-agentcore-control", region_name=target_region())'),
    "ambiguous aws-targets accepted": (DH, "    if len(regions) != 1:\n", "    if False:\n"),
    "bad --role-arn accepted": (DH, "    if not ROLE_ARN_RE.fullmatch(args.role_arn):\n", "    if False:\n"),
    "bad --region accepted": (DH, "    if not REGION_RE.fullmatch(args.region):\n", "    if False:\n"),
    # deploy.sh
    "deploy.sh hard-codes the region": (SH, 'export AWS_REGION="$REGION"\n',
                                        'REGION="us-east-1"\nexport AWS_REGION="$REGION"\n'),
    "deploy.sh does not refuse a disagreeing env": (SH, "    exit 1\n  fi\ndone\n", "  fi\ndone\n"),
    "deploy.sh ignores AWS_DEFAULT_REGION": (SH, "for VAR in AWS_REGION AWS_DEFAULT_REGION; do",
                                             "for VAR in AWS_REGION; do"),
    "deploy.sh does not export the region": (SH, 'export AWS_REGION="$REGION"\n', ""),
    "deploy.sh continues on unreadable targets": (SH, '(see the error above)." >&2\n  exit 1\n}\n',
                                                  '(see the error above)." >&2\n}\n'),
    # the spec
    "spec timeout shortened": (SPEC, '"timeoutSeconds": 900', '"timeoutSeconds": 60'),
    "spec drops DELETING from failed": (SPEC, '"failed": ["CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED", "DELETING"]',
                                        '"failed": ["CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED"]'),
    "spec timeout exit code is 0": (SPEC, '"timeout": {"code": 4', '"timeout": {"code": 0'),
    # the region scan's own guards (in the test file)
    "scan zero-file guard dropped": (TEST, "    if not files:\n        raise AssertionError(f\"the region scan read 0",
                                     "    if False:\n        raise AssertionError(f\"the region scan read 0"),
    "scan zero-argument guard dropped": (TEST, "    if not seen:\n", "    if False:\n"),
    "scan accepts any non-literal default": (TEST, "            elif not (isinstance(default, ast.Call)",
                                             "            elif False and not (isinstance(default, ast.Call)"),
    # invoke.py, the fourth region source
    "invoke.py --region back to us-west-2": (INVOKE, 'parser.add_argument("--region", default="us-east-1"',
                                             'parser.add_argument("--region", default="us-west-2"'),
    "invoke.py function default back to us-west-2": (INVOKE, '    region: str = "us-east-1",\n',
                                                     '    region: str = "us-west-2",\n'),
}


def run(mutant):
    """Exit code of the test run on a fresh copy (with `mutant` applied), and the names of the tests that went red."""
    d = pathlib.Path(tempfile.mkdtemp(prefix="deploy-harness-mutant-"))
    try:
        for pattern in COPY:
            for src in sorted(ROOT.glob(pattern)):
                dst = d / src.relative_to(ROOT)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)  # not copy2: a fresh mtime, never the original's
        if mutant:
            rel, old, new = mutant
            p = d / rel
            text = p.read_text()
            if text.count(old) != 1:
                raise SystemExit(f"mutation text found {text.count(old)} times in {rel}: {old!r}")
            p.write_text(text.replace(old, new))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        cwd = d / "app" / "ui-test-agent"
        p = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_deploy_harness"], cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=600)
        if list(d.rglob("__pycache__")):
            raise SystemExit("bytecode was written despite -B; a stale .pyc could serve the original")
        red = sorted(set(re.findall(r"^(?:FAIL|ERROR): (test_\w+) \(", p.stderr, re.M)))
        return p.returncode, red
    finally:
        shutil.rmtree(d)


if __name__ == "__main__":
    code, red = run(None)
    if code != 0:
        print(f"baseline is red: {red}")
        sys.exit(2)
    survivors = []
    for name, mutant in M.items():
        code, red = run(mutant)
        if code == 0:
            survivors.append(name)
        print(f"{'SURVIVED' if code == 0 else 'killed  '}  {name}: {', '.join(red) or '-'}")
    print(f"baseline green; {len(M)} mutants; {len(M) - len(survivors)} killed, {len(survivors)} survived")
    sys.exit(1 if survivors else 0)
