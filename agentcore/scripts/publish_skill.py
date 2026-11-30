#!/usr/bin/env python3
"""
Publish a harness skill to a content-addressed S3 prefix, so a harness version that names it always loads the same
bytes (WS3). A Git skill source has no ref: every session re-fetches the default branch. An S3 prefix named by the
skill's own tree hash can't change under its URI, because a different tree gets a different prefix.

The rules are in harness_release_spec.json (`skills`):
  - tree hash = sha256 over "<path>\\0<sha256 of the file>\\n" for every regular file, sorted by path. A symlink, a
    non-regular file or an empty directory refuses. SKILL.md must exist, and its frontmatter `name:` must be the skill.
  - prefix = skills/<skill>/<tree>/, in a bucket the harness execution role can only read (Get + List).
  - every object is written with IfNoneMatch='*' and a SHA-256 checksum, so nothing is ever overwritten. A prefix that
    already holds other bytes, or an extra key, refuses: content-addressed prefixes are immutable.
  - then everything is read back: the listing must be exactly the files, and the tree recomputed from the downloaded
    bytes must equal the hash. Only then is the URI printed.

Usage (from the repo root; boto3 >= the spec's minBoto3):
  python agentcore/scripts/publish_skill.py publish --skill ui-testing [--dry-run]
  python agentcore/scripts/publish_skill.py verify --uri s3://<bucket>/skills/ui-testing/<tree>/ \
      [--execution-role-arn arn:aws:iam::<account>:role/<harness execution role>]

verify --execution-role-arn also proves the read-only rule above instead of trusting it: IAM's policy simulator
(SimulatePrincipalPolicy, with the bucket's own policy as the resource policy when it has one) must answer
implicitDeny or explicitDeny for s3:PutObject and s3:DeleteObject on arn:aws:s3:::<bucket>/skills/<skill>/<tree>/*.
An agent shell that could write there could poison the skill every later session loads. The caller needs
iam:SimulatePrincipalPolicy on the role and s3:GetBucketPolicy on the bucket; if either is denied, verify refuses.

Exit codes:
  0  published (or already published) and read back; or verified
  2  boto3 missing or too old
  4  refused: an invalid skill directory, a missing bucket, or a prefix holding other content; or (verify
     --execution-role-arn) the execution role may put or delete under the prefix, a decision is missing, or the
     bucket policy / simulation can't be read (needs iam:SimulatePrincipalPolicy + s3:GetBucketPolicy)
  5  the read-back does not match: do NOT use this URI
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
SPEC = json.load(open(os.path.join(HERE, "harness_release_spec.json"), encoding="utf-8"))
TREE = re.compile(r"^[0-9a-f]{64}$")
WRITE_ACTIONS = ("s3:PutObject", "s3:DeleteObject")  # what the execution role must be denied on a skill prefix
DENIED = ("implicitDeny", "explicitDeny")


class PublishError(Exception):
    """Refused before anything is trusted (exit 4)."""


class ReadBackError(Exception):
    """What S3 holds is not what was published (exit 5)."""


def _code(e) -> str:
    r = getattr(e, "response", None) or {}
    return str((r.get("Error") or {}).get("Code") or type(e).__name__)


def tree_hash(skill_dir: str):
    """(tree hex, [(path, sha256 hex, bytes)]) for every regular file, sorted by path as UTF-8 bytes."""
    files = []
    for root, dirs, names in os.walk(skill_dir, followlinks=False):
        for d in dirs:
            if os.path.islink(os.path.join(root, d)):
                raise PublishError(f"{os.path.join(root, d)} is a symlink")
        if not dirs and not names and os.path.normpath(root) != os.path.normpath(skill_dir):
            raise PublishError(f"{root} is an empty directory (S3 can't hold it, so the tree would differ)")
        for n in names:
            p = os.path.join(root, n)
            mode = os.lstat(p).st_mode
            if stat.S_ISLNK(mode):
                raise PublishError(f"{p} is a symlink")
            if not stat.S_ISREG(mode):
                raise PublishError(f"{p} is not a regular file")
            with open(p, "rb") as f:
                data = f.read()
            files.append((os.path.relpath(p, skill_dir).replace(os.sep, "/"), hashlib.sha256(data).hexdigest(), data))
    files.sort(key=lambda f: f[0].encode("utf-8"))
    return _tree_of([(path, digest) for path, digest, _ in files]), files


def _tree_of(entries) -> str:
    h = hashlib.sha256()
    for path, digest in entries:
        h.update(SPEC["skills"]["treeHash"]["entry"].format(path=path, sha256=digest).encode("utf-8"))
    return h.hexdigest()


def check_skill(skill_dir: str, skill: str):
    """The tree, after the spec's checks: SKILL.md present, frontmatter name == skill, total size under the cap."""
    tree, files = tree_hash(skill_dir)
    by_path = {f[0]: f[2] for f in files}
    for req in SPEC["skills"]["required"]:
        if req not in by_path:
            raise PublishError(f"{skill_dir} has no {req}")
    text = by_path["SKILL.md"].decode("utf-8", errors="replace")
    if not text.startswith("---\n") or "\n---" not in text[4:]:
        raise PublishError("SKILL.md has no YAML frontmatter (AGENTS.md: it must start with ---)")
    front = text[4:text.index("\n---", 4)]
    names = [m.group(1) for m in (re.match(SPEC["skills"]["frontmatterName"], line) for line in front.splitlines()) if m]
    if names != [skill]:
        raise PublishError(f"SKILL.md frontmatter name is {names or 'missing'}, not {skill!r}")
    size = sum(len(f[2]) for f in files)
    if size > SPEC["skills"]["maxBytes"]:
        raise PublishError(f"the skill is {size} bytes; the harness limit is {SPEC['skills']['maxBytes']} bytes")
    return tree, files


def _list(s3, bucket: str, prefix: str) -> dict:
    """{key: size} for every object under prefix, following continuation tokens to the end."""
    out, token = {}, None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
        page = s3.list_objects_v2(**kw)
        for o in page.get("Contents", []):
            out[o["Key"]] = o.get("Size")
        if not page.get("IsTruncated"):
            return out
        token = page["NextContinuationToken"]


def _get(s3, bucket: str, key: str) -> bytes:
    return s3.get_object(Bucket=bucket, Key=key)["Body"].read()


def _read_back(s3, bucket: str, prefix: str, want: dict) -> str:
    """Every key under prefix must be exactly `want` ({path: sha256}); returns the tree of the downloaded bytes."""
    keys = _list(s3, bucket, prefix)
    got_paths = sorted(k[len(prefix):] for k in keys)
    if got_paths != sorted(want):
        raise ReadBackError(f"{prefix} holds {got_paths}, expected {sorted(want)}")
    entries = []
    for path in sorted(want, key=lambda p: p.encode("utf-8")):
        digest = hashlib.sha256(_get(s3, bucket, prefix + path)).hexdigest()
        if digest != want[path]:
            raise ReadBackError(f"{prefix}{path}: sha256 {digest[:12]}… != {want[path][:12]}…")
        entries.append((path, digest))
    return _tree_of(entries)


def publish(s3, bucket: str, skill: str, skill_dir: str, dry_run: bool = False) -> str:
    """Upload the skill to its content-addressed prefix and read it back. Returns the s3:// URI."""
    tree, files = check_skill(skill_dir, skill)
    prefix = SPEC["skills"]["prefixTemplate"].format(skill=skill, tree=tree)
    uri = SPEC["skills"]["uriTemplate"].format(bucket=bucket, skill=skill, tree=tree)
    print(f"— {skill}: {len(files)} files, tree {tree[:12]}…, -> {uri}", flush=True)
    if dry_run:
        print("— dry run: nothing written", flush=True)
        return uri
    want = {path: digest for path, digest, _ in files}
    try:
        existing = _list(s3, bucket, prefix)
    except Exception as e:  # noqa: BLE001 — a missing bucket or no access: refuse, write nothing
        raise PublishError(f"can't list s3://{bucket}/{prefix} ({_code(e)})") from None
    extra = sorted(k[len(prefix):] for k in existing if k[len(prefix):] not in want)
    if extra:
        raise PublishError(f"{prefix} holds keys this tree doesn't have ({', '.join(extra)}): prefixes are immutable")
    for key in existing:  # a publish that stopped halfway left some keys: each must already be this content
        path = key[len(prefix):]
        if hashlib.sha256(_get(s3, bucket, key)).hexdigest() != want[path]:
            raise PublishError(f"{key} holds other bytes than this tree: content-addressed prefixes are immutable")
    missing = [(p, d, b) for p, d, b in files if prefix + p not in existing]
    if not missing:
        print("— already published; reading it back", flush=True)
    for path, digest, data in missing:
        try:
            s3.put_object(Bucket=bucket, Key=prefix + path, Body=data, IfNoneMatch="*",
                          ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode())
        except Exception as e:  # noqa: BLE001
            raise PublishError(f"put {prefix}{path} failed ({_code(e)})") from None
    got = _read_back(s3, bucket, prefix, want)
    if got != tree:
        raise ReadBackError(f"the tree read back is {got[:12]}…, not {tree[:12]}…")
    print(f"— read back: {len(files)} objects, tree {tree[:12]}… matches", flush=True)
    return uri


def parse_uri(uri: str):
    """(bucket, skill, tree) from s3://bucket/skills/<skill>/<tree>/, or PublishError."""
    m = re.fullmatch(r"s3://([^/]+)/skills/([^/]+)/([^/]+)/", uri)
    if not m or not TREE.match(m.group(3)):
        raise PublishError(f"{uri} is not s3://<bucket>/skills/<skill>/<64-hex tree>/")
    return m.group(1), m.group(2), m.group(3)


def check_role_cannot_write(s3, iam, bucket: str, prefix: str, role_arn: str, keys=()) -> dict:
    """{action: decision} from IAM's policy simulator for the role writing under prefix; PublishError unless every
    result for every action in WRITE_ACTIONS is a deny. The bucket policy, when there is one, is simulated with it.
    The simulator matches a resource string literally, so besides `<prefix>*` every existing object key is simulated
    too: a grant on one exact key (`.../<tree>/SKILL.md`) does not match `<prefix>*`."""
    resource = f"arn:aws:s3:::{bucket}/{prefix}*"
    resources = [resource] + [f"arn:aws:s3:::{bucket}/{k}" for k in sorted(keys)]
    try:
        policy = s3.get_bucket_policy(Bucket=bucket)["Policy"]
    except Exception as e:  # noqa: BLE001
        if _code(e) == "NoSuchBucketPolicy":
            policy = None
        else:
            raise PublishError(f"can't read the bucket policy of {bucket} ({_code(e)}); needs s3:GetBucketPolicy") from None
    kw = {"PolicySourceArn": role_arn, "ActionNames": list(WRITE_ACTIONS), "ResourceArns": resources}
    if policy is not None:
        kw["ResourcePolicy"] = policy
    results, marker = [], None
    try:
        while True:
            resp = iam.simulate_principal_policy(**kw, **({"Marker": marker} if marker else {}))
            results += resp.get("EvaluationResults", [])
            if not resp.get("IsTruncated"):
                break
            marker = resp["Marker"]
    except Exception as e:  # noqa: BLE001 — a simulation that can't run must not report clean
        raise PublishError(f"can't simulate {role_arn} ({_code(e)}); needs iam:SimulatePrincipalPolicy") from None
    decisions, answered = {}, set()
    for r in results:
        action = r.get("EvalActionName")
        # With a ResourcePolicy the real simulator answers one result per action, named by the policy's resource
        # template (arn:aws:s3:::${BucketName}/${KeyName}), with each requested resource and ITS decision in
        # ResourceSpecificResults (measured live, issue #104 4a). Judge every resource by its own decision.
        per = r.get("ResourceSpecificResults") or [{"EvalResourceName": r.get("EvalResourceName") or resource,
                                                    "EvalResourceDecision": r.get("EvalDecision")}]
        for x in per:
            where, d = x.get("EvalResourceName"), x.get("EvalResourceDecision")
            decisions.setdefault(action, d)
            answered.add((action, where))
            if d not in DENIED:
                raise PublishError(f"{role_arn} gets {action} {d} on {where}: the execution role can write the skill")
    unanswered = [f"{a} on {res}" for a in WRITE_ACTIONS for res in resources if (a, res) not in answered]
    if unanswered:
        raise PublishError(f"the simulator returned no result for {', '.join(unanswered)}")
    print(f"— execution role {role_arn} on {resource} "
          f"({'with' if policy is not None else 'no'} bucket policy): "
          + ", ".join(f"{a} {decisions[a]}" for a in WRITE_ACTIONS), flush=True)
    return decisions


def verify(s3, uri: str, iam=None, execution_role_arn=None) -> str:
    """Recompute the tree from what S3 holds under the URI; ReadBackError unless it equals the URI's own hash.
    With execution_role_arn (and an iam client), also PublishError unless that role is denied every write there."""
    bucket, skill, tree = parse_uri(uri)
    prefix = SPEC["skills"]["prefixTemplate"].format(skill=skill, tree=tree)
    keys = _list(s3, bucket, prefix)
    entries = sorted(((k[len(prefix):], hashlib.sha256(_get(s3, bucket, k)).hexdigest()) for k in keys),
                     key=lambda e: e[0].encode("utf-8"))
    got = _tree_of(entries)
    if not entries or got != tree:
        raise ReadBackError(f"{uri}: the objects hash to {got[:12]}…, not {tree[:12]}…")
    print(f"— verified {uri}: {len(entries)} objects", flush=True)
    if execution_role_arn:
        if iam is None:
            raise PublishError("--execution-role-arn needs an iam client to simulate the role")
        check_role_cannot_write(s3, iam, bucket, prefix, execution_role_arn, keys=keys)
    return got


def _boto3_client(service: str, region: str):
    import boto3
    want = tuple(int(x) for x in SPEC["minBoto3"].split("."))
    if tuple(int(x) for x in boto3.__version__.split(".")[:3]) < want:
        print(f"ERROR: boto3 {boto3.__version__} too old; need >= {SPEC['minBoto3']}", file=sys.stderr)
        raise SystemExit(2)
    return boto3.client(service, region_name=region)


def _boto3_s3(region: str):
    return _boto3_client("s3", region)


def main(argv=None, s3=None, iam=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--skill", required=True)
    p.add_argument("--skill-dir", default="")
    p.add_argument("--bucket", default="")
    p.add_argument("--account", default="")
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    p.add_argument("--dry-run", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--uri", required=True)
    v.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    v.add_argument("--execution-role-arn", default="",
                   help="also refuse (exit 4) unless IAM's simulator denies this role s3:PutObject/DeleteObject there")
    args = ap.parse_args(argv)
    try:
        s3 = s3 or _boto3_s3(args.region)
        if args.cmd == "verify":
            if args.execution_role_arn:
                iam = iam or _boto3_client("iam", args.region)
            verify(s3, args.uri, iam=iam, execution_role_arn=args.execution_role_arn or None)
            return 0
        skill_dir = args.skill_dir or next(os.path.join(REPO, h["skillDir"]) for h in SPEC["harnesses"].values()
                                           if h["skill"] == args.skill)
        bucket = args.bucket
        if not bucket:
            account = args.account
            if not account:
                import boto3
                account = boto3.client("sts", region_name=args.region).get_caller_identity()["Account"]
            bucket = SPEC["skills"]["bucketTemplate"].format(account=account, region=args.region)
        uri = publish(s3, bucket, args.skill, skill_dir, dry_run=args.dry_run)
        print("DESIRED skills: " + json.dumps([{"s3": {"uri": uri}}]), flush=True)
        return 0
    except PublishError as e:
        print(f"ERROR (refused): {e}", file=sys.stderr)
        return 4
    except ReadBackError as e:
        print(f"ERROR (read-back mismatch; do not use this URI): {e}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    sys.exit(main())
