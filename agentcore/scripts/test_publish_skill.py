"""Stdlib-only tests for publish_skill.py (run from agentcore/scripts: python3 -m unittest test_publish_skill).
The rules are in harness_release_spec.json. FakeS3 refuses what S3 refuses (IfNoneMatch on an existing key -> 412,
a missing key -> 404) and pages its listing; LyingS3 returns other bytes on read-back. FakeIam answers
SimulatePrincipalPolicy from a decision table, paged like IAM, and rejects parameter names botocore's model lacks."""
import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import unittest

for name in ("boto3", "botocore", "botocore.exceptions"):
    sys.modules.setdefault(name, types.ModuleType(name))

import publish_skill as ps  # noqa: E402

SPEC = ps.SPEC
SKILL_MD = "---\nname: ui-testing\ndescription: test\n---\n# UI testing\n"


class S3Error(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeS3:
    def __init__(self, page=1000, buckets=("skills-bucket",)):
        self.objects, self.calls, self.page, self.buckets = {}, [], page, set(buckets)

    def _bucket(self, b):
        if b not in self.buckets:
            raise S3Error("NoSuchBucket", 404)

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, ChecksumSHA256=None, ContentType=None):
        self._bucket(Bucket)
        self.calls.append(("put", Key, IfNoneMatch, ChecksumSHA256))
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            raise S3Error("PreconditionFailed", 412)
        if ChecksumSHA256 is not None and base64.b64encode(hashlib.sha256(Body).digest()).decode() != ChecksumSHA256:
            raise S3Error("BadDigest", 400)
        self.objects[(Bucket, Key)] = bytes(Body)
        return {"ETag": '"x"'}

    def get_object(self, Bucket, Key):
        self._bucket(Bucket)
        self.calls.append(("get", Key))
        if (Bucket, Key) not in self.objects:
            raise S3Error("NoSuchKey", 404)
        return {"Body": io.BytesIO(self.read(Bucket, Key))}

    def read(self, Bucket, Key):
        return self.objects[(Bucket, Key)]

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        self._bucket(Bucket)
        self.calls.append(("list", Prefix, ContinuationToken))
        keys = sorted(k for b, k in self.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        chunk = keys[start:start + self.page]
        out = {"KeyCount": len(chunk), "Contents": [{"Key": k, "Size": len(self.objects[(Bucket, k)])} for k in chunk]}
        if not chunk:
            del out["Contents"]
        if start + self.page < len(keys):
            out.update(IsTruncated=True, NextContinuationToken=str(start + self.page))
        else:
            out["IsTruncated"] = False
        return out

    def get_bucket_policy(self, Bucket, ExpectedBucketOwner=None):
        """The bucket's policy JSON string; S3's NoSuchBucketPolicy (404) when it has none, or policy_error if set."""
        self._bucket(Bucket)
        self.calls.append(("get_bucket_policy", Bucket))
        if getattr(self, "policy_error", None):
            raise S3Error(self.policy_error, 403)
        policy = getattr(self, "policies", {}).get(Bucket)
        if policy is None:
            raise S3Error("NoSuchBucketPolicy", 404)
        return {"Policy": policy}

    def puts(self):
        return [c for c in self.calls if c[0] == "put"]


# SimulatePrincipalPolicy's input members in botocore's iam model (boto3 1.43.67), so a misspelt parameter fails here.
SIMULATE_MEMBERS = {"PolicySourceArn", "PolicyInputList", "PermissionsBoundaryPolicyInputList", "PolicyExclusionList",
                    "ActionNames", "ResourceArns", "ResourcePolicy", "ResourceOwner", "CallerArn", "ContextEntries",
                    "ResourceHandlingOption", "MaxItems", "Marker"}
ROLE = "arn:aws:iam::111122223333:role/HarnessExecutionRole"


class FakeIam:
    """Answers SimulatePrincipalPolicy from a decision table {action: EvalDecision} (default implicitDeny), one result
    per (action, resource). `page` splits EvaluationResults into pages joined by IsTruncated/Marker; `drop` leaves an
    action out of the answer; `extra` results are appended after the real ones."""
    def __init__(self, decisions=None, page=None, drop=(), extra=(), error=None):
        self.decisions, self.page, self.drop, self.extra, self.error = dict(decisions or {}), page, set(drop), list(extra), error
        self.calls = []

    def simulate_principal_policy(self, **kw):
        unknown = set(kw) - SIMULATE_MEMBERS
        if unknown or not {"PolicySourceArn", "ActionNames"} <= set(kw):
            raise TypeError(f"bad SimulatePrincipalPolicy parameters: {sorted(unknown) or sorted(kw)}")
        self.calls.append(dict(kw))
        if self.error:
            raise S3Error(self.error, 403)
        def decide(a, r):  # a (action, resource-suffix) entry beats a plain action entry
            hit = [d for k, d in self.decisions.items() if isinstance(k, tuple) and k[0] == a and r.endswith(k[1])]
            return hit[0] if hit else self.decisions.get(a, "implicitDeny")
        results = [{"EvalActionName": a, "EvalResourceName": r, "EvalDecision": decide(a, r)}
                   for a in kw["ActionNames"] if a not in self.drop for r in kw.get("ResourceArns") or ["*"]]
        results += self.extra
        if not self.page:
            return {"EvaluationResults": results, "IsTruncated": False}
        start = int(kw.get("Marker") or 0)
        out = {"EvaluationResults": results[start:start + self.page], "IsTruncated": start + self.page < len(results)}
        if out["IsTruncated"]:
            out["Marker"] = str(start + self.page)
        return out


class LyingS3(FakeS3):
    """Stores what it is given, but hands back one changed byte on read: the read-back must catch it."""
    def read(self, Bucket, Key):
        b = super().read(Bucket, Key)
        return (b[:-1] + bytes([b[-1] ^ 1])) if Key.endswith("SKILL.md") else b


def make_skill(files=None):
    d = tempfile.mkdtemp()
    for rel, content in (files or {"SKILL.md": SKILL_MD, "references/rules.md": "be careful\n",
                                   "scripts/check.sh": "#!/bin/sh\necho ok\n"}).items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(content.encode() if isinstance(content, str) else content)
    return d


def independent_tree_hash(d):
    """The spec's formula, written out again here so the test doesn't trust the code under test."""
    entries = []
    for root, _, files in os.walk(d):
        for n in files:
            p = os.path.join(root, n)
            rel = os.path.relpath(p, d).replace(os.sep, "/")
            entries.append((rel.encode(), hashlib.sha256(open(p, "rb").read()).hexdigest()))
    h = hashlib.sha256()
    for rel, digest in sorted(entries):
        h.update(rel + b"\0" + digest.encode() + b"\n")
    return h.hexdigest()


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        r = fn(*a, **kw)
    return r, out.getvalue()


class TreeHashTest(unittest.TestCase):
    def test_the_hash_is_the_spec_formula(self):
        d = make_skill()
        tree, files = ps.tree_hash(d)
        self.assertEqual(tree, independent_tree_hash(d))
        self.assertEqual([f[0] for f in files], ["SKILL.md", "references/rules.md", "scripts/check.sh"])
        self.assertEqual(SPEC["skills"]["treeHash"]["entry"], "{path}\u0000{sha256}\n")

    def test_any_change_to_content_name_or_set_changes_the_hash(self):
        base = ps.tree_hash(make_skill())[0]
        variants = [
            {"SKILL.md": SKILL_MD + " ", "references/rules.md": "be careful\n", "scripts/check.sh": "#!/bin/sh\necho ok\n"},
            {"SKILL.md": SKILL_MD, "references/rule.md": "be careful\n", "scripts/check.sh": "#!/bin/sh\necho ok\n"},
            {"SKILL.md": SKILL_MD, "references/rules.md": "be careful\n"},
            {"SKILL.md": SKILL_MD, "references/rules.md": "be careful\n", "scripts/check.sh": "#!/bin/sh\necho ok\n", "x": ""},
        ]
        self.assertEqual(len({base, *(ps.tree_hash(make_skill(v))[0] for v in variants)}), 5)

    def test_a_path_and_content_cannot_be_shifted_into_each_other(self):
        # "a" + "\0" separates the path from its digest, so moving bytes between them can't collide.
        self.assertNotEqual(ps.tree_hash(make_skill({"SKILL.md": SKILL_MD, "ab": "c"}))[0],
                            ps.tree_hash(make_skill({"SKILL.md": SKILL_MD, "a": "bc"}))[0])

    def test_refusals(self):
        d = make_skill()
        os.symlink(os.path.join(d, "SKILL.md"), os.path.join(d, "link.md"))
        with self.assertRaisesRegex(ps.PublishError, "symlink"):
            ps.tree_hash(d)
        d = make_skill({"README.md": "x"})
        with self.assertRaisesRegex(ps.PublishError, "SKILL.md"):
            ps.check_skill(d, "ui-testing")
        d = make_skill({"SKILL.md": SKILL_MD})
        os.makedirs(os.path.join(d, "empty"))
        with self.assertRaisesRegex(ps.PublishError, "empty directory"):
            ps.tree_hash(d)

    def test_the_frontmatter_name_must_be_the_skill(self):
        d = make_skill({"SKILL.md": SKILL_MD.replace("ui-testing", "bug-fixing")})
        with self.assertRaisesRegex(ps.PublishError, "bug-fixing"):
            ps.check_skill(d, "ui-testing")
        d = make_skill({"SKILL.md": "# no frontmatter\n"})
        with self.assertRaisesRegex(ps.PublishError, "frontmatter"):
            ps.check_skill(d, "ui-testing")

    def test_the_size_cap(self):
        d = make_skill()
        real = SPEC["skills"]["maxBytes"]
        SPEC["skills"]["maxBytes"] = 10
        try:
            with self.assertRaisesRegex(ps.PublishError, "bytes"):
                ps.check_skill(d, "ui-testing")
        finally:
            SPEC["skills"]["maxBytes"] = real

    def test_the_real_ui_testing_skill_passes_the_checks(self):
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
        d = os.path.join(repo, SPEC["harnesses"]["UITestAgentHarness"]["skillDir"])
        tree, files = ps.check_skill(d, "ui-testing")
        self.assertRegex(tree, r"^[0-9a-f]{64}$")
        self.assertIn("SKILL.md", [f[0] for f in files])


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.d = make_skill()
        self.tree = independent_tree_hash(self.d)
        self.prefix = f"skills/ui-testing/{self.tree}/"

    def test_publish_uploads_every_file_once_with_if_none_match_and_a_checksum_then_reads_back(self):
        s3 = FakeS3()
        uri, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        self.assertEqual(uri, f"s3://skills-bucket/{self.prefix}")
        puts = s3.puts()
        self.assertEqual(sorted(p[1] for p in puts), [self.prefix + f for f in ("SKILL.md", "references/rules.md", "scripts/check.sh")])
        self.assertTrue(all(p[2] == "*" and p[3] for p in puts))
        gets = [c for c in s3.calls if c[0] == "get"]
        self.assertEqual(len(gets), 3)  # every object read back after the upload
        self.assertGreater(s3.calls.index(gets[0]), s3.calls.index(puts[-1]))

    def test_a_second_publish_writes_nothing_and_returns_the_same_uri(self):
        s3 = FakeS3()
        uri1, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        n = len(s3.puts())
        uri2, out = quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        self.assertEqual((uri2, len(s3.puts())), (uri1, n))
        self.assertIn("already published", out)

    def test_a_publish_that_stopped_halfway_is_completed(self):
        s3 = FakeS3()
        s3.objects[("skills-bucket", self.prefix + "SKILL.md")] = SKILL_MD.encode()
        uri, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        self.assertEqual(sorted(p[1] for p in s3.puts()), [self.prefix + "references/rules.md", self.prefix + "scripts/check.sh"])
        self.assertTrue(uri.endswith(self.prefix))

    def test_a_prefix_holding_other_bytes_is_refused_without_a_write(self):
        s3 = FakeS3()
        s3.objects[("skills-bucket", self.prefix + "SKILL.md")] = b"poisoned"
        with self.assertRaisesRegex(ps.PublishError, "immutable"):
            quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        self.assertEqual(s3.puts(), [])

    def test_a_prefix_with_an_extra_key_is_refused_without_a_write(self):
        s3 = FakeS3()
        s3.objects[("skills-bucket", self.prefix + "extra.md")] = b"x"
        with self.assertRaisesRegex(ps.PublishError, "extra.md"):
            quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)
        self.assertEqual(s3.puts(), [])

    def test_a_read_back_that_differs_fails_and_returns_no_uri(self):
        s3 = LyingS3()
        with self.assertRaisesRegex(ps.ReadBackError, r"SKILL\.md: sha256"):  # names the object that differs
            quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)

    def test_a_key_that_vanishes_or_appears_after_the_upload_is_a_read_back_error(self):
        class Vanishing(FakeS3):
            def put_object(self, **kw):
                out = super().put_object(**kw)
                if kw["Key"].endswith("scripts/check.sh"):
                    del self.objects[(kw["Bucket"], kw["Key"])]  # accepted, then gone
                return out
        class Intruder(FakeS3):
            def put_object(self, **kw):
                out = super().put_object(**kw)
                self.objects[(kw["Bucket"], kw["Key"].rsplit("/", 1)[0] + "/intruder.md")] = b"x"
                return out
        for s3 in (Vanishing(), Intruder()):
            with self.assertRaisesRegex(ps.ReadBackError, "holds", msg=type(s3).__name__):
                quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d)

    def test_a_listing_that_pages_is_read_to_the_end(self):
        files = {"SKILL.md": SKILL_MD, **{f"references/r{i:02d}.md": str(i) for i in range(7)}}
        d = make_skill(files)
        s3 = FakeS3(page=2)
        uri, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", d)
        n = len(s3.puts())
        quiet(ps.publish, s3, "skills-bucket", "ui-testing", d)  # needs the whole listing to see it's complete
        self.assertEqual((n, len(s3.puts())), (8, 8))
        self.assertGreater(len([c for c in s3.calls if c[0] == "list" and c[2]]), 2)

    def test_a_missing_bucket_is_refused(self):
        with self.assertRaises(ps.PublishError):
            quiet(ps.publish, FakeS3(buckets=()), "skills-bucket", "ui-testing", self.d)

    def test_dry_run_writes_nothing_and_names_the_uri(self):
        s3 = FakeS3()
        uri, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", self.d, dry_run=True)
        self.assertEqual((uri, s3.puts()), (f"s3://skills-bucket/{self.prefix}", []))


class VerifyTest(unittest.TestCase):
    def test_verify_recomputes_the_tree_from_s3(self):
        d = make_skill()
        s3 = FakeS3()
        uri, _ = quiet(ps.publish, s3, "skills-bucket", "ui-testing", d)
        self.assertEqual(quiet(ps.verify, s3, uri)[0], independent_tree_hash(d))
        s3.objects[("skills-bucket", uri.split("/", 3)[3] + "references/rules.md")] = b"tampered"
        with self.assertRaises(ps.ReadBackError):
            quiet(ps.verify, s3, uri)

    def test_verify_refuses_an_empty_prefix_even_when_its_name_is_the_empty_tree(self):
        empty = hashlib.sha256(b"").hexdigest()  # the tree of zero files: an empty listing would match it
        with self.assertRaises(ps.ReadBackError):
            quiet(ps.verify, FakeS3(buckets=("b",)), f"s3://b/skills/ui-testing/{empty}/")

    def test_verify_refuses_a_uri_that_is_not_content_addressed(self):
        for bad in ("s3://b/skills/ui-testing/latest/", "s3://b/skills/ui-testing/" + "0" * 64, "https://x/y/"):
            with self.assertRaises(ps.PublishError, msg=bad):
                ps.parse_uri(bad)


class ExecutionRoleTest(unittest.TestCase):
    """verify --execution-role-arn: the role that runs the agent's shell must not be able to write the skill prefix."""
    def setUp(self):
        self.d = make_skill()
        self.s3 = FakeS3()
        self.uri, _ = quiet(ps.publish, self.s3, "skills-bucket", "ui-testing", self.d)
        self.resource = f"arn:aws:s3:::skills-bucket/skills/ui-testing/{independent_tree_hash(self.d)}/*"

    def run_verify(self, iam):
        return quiet(ps.verify, self.s3, self.uri, iam=iam, execution_role_arn=ROLE)

    def test_a_role_denied_both_writes_passes_and_the_decisions_are_printed(self):
        iam = FakeIam()
        got, out = self.run_verify(iam)
        self.assertEqual(got, independent_tree_hash(self.d))
        self.assertEqual(len(iam.calls), 1)
        call = iam.calls[0]
        self.assertEqual(call["PolicySourceArn"], ROLE)
        self.assertEqual(sorted(call["ActionNames"]), ["s3:DeleteObject", "s3:PutObject"])
        self.assertIn("s3:PutObject implicitDeny", out)
        self.assertIn("s3:DeleteObject implicitDeny", out)

    def test_the_resources_are_the_prefix_and_every_object_key(self):
        iam = FakeIam()
        self.run_verify(iam)
        base = self.resource[:-1]  # .../<tree>/
        self.assertEqual(iam.calls[0]["ResourceArns"],
                         [self.resource] + [base + k for k in ("SKILL.md", "references/rules.md", "scripts/check.sh")])

    def test_a_grant_on_one_exact_key_is_refused(self):
        # The simulator matches the resource string literally: `<prefix>*` alone would miss a grant on one key.
        for action in ("s3:PutObject", "s3:DeleteObject"):
            with self.assertRaisesRegex(ps.PublishError, rf"{action} allowed on .*/SKILL\.md", msg=action):
                self.run_verify(FakeIam({(action, "/SKILL.md"): "allowed"}))

    def test_a_missing_result_for_one_key_is_refused(self):
        class DropsOneKey(FakeIam):
            def simulate_principal_policy(self, **kw):
                out = super().simulate_principal_policy(**kw)
                out["EvaluationResults"] = [r for r in out["EvaluationResults"] if not r["EvalResourceName"].endswith("/SKILL.md")]
                return out
        with self.assertRaisesRegex(ps.PublishError, "no result for .*SKILL.md"):
            self.run_verify(DropsOneKey())

    # Issue #104 4a (2026-11-30): with a ResourcePolicy and several ResourceArns, the real simulator answers ONE result
    # per action, named by the policy's template, with each resource in ResourceSpecificResults. Recorded live
    # (account redacted), it read "no result" for every resource until the parser learned this shape.
    def grouped(self, put="explicitDeny", delete="explicitDeny", per=None):
        class Grouped(FakeIam):
            def simulate_principal_policy(fake, **kw):
                fake.calls.append(dict(kw))
                out = []
                for a in kw["ActionNames"]:
                    top = put if a == "s3:PutObject" else delete
                    out.append({"EvalActionName": a, "EvalResourceName": "arn:aws:s3:::${BucketName}/${KeyName}",
                                "EvalDecision": top,
                                "ResourceSpecificResults": [
                                    {"EvalResourceName": r, "EvalResourceDecision": (per or {}).get((a, r.rsplit("/", 1)[-1]), top)}
                                    for r in kw["ResourceArns"]]})
                return {"EvaluationResults": out, "IsTruncated": False}
        return Grouped()

    def test_the_real_grouped_shape_with_every_resource_denied_passes(self):
        iam = self.grouped()
        got, out = self.run_verify(iam)
        self.assertEqual(got, independent_tree_hash(self.d))
        self.assertIn("s3:PutObject explicitDeny", out)

    def test_the_grouped_shape_checks_each_resource_not_the_top_decision(self):
        # one exact key allowed while the template-level answer says deny: must refuse, naming that key
        iam = self.grouped(per={("s3:PutObject", "SKILL.md"): "allowed"})
        with self.assertRaisesRegex(ps.PublishError, r"s3:PutObject allowed on .*SKILL\.md"):
            self.run_verify(iam)

    def test_the_grouped_shape_missing_a_resource_is_unanswered(self):
        class Short(FakeIam):
            def simulate_principal_policy(fake, **kw):
                return {"EvaluationResults": [{"EvalActionName": a, "EvalResourceName": "arn:aws:s3:::${BucketName}/${KeyName}",
                                               "EvalDecision": "explicitDeny",
                                               "ResourceSpecificResults": [{"EvalResourceName": kw["ResourceArns"][0],
                                                                            "EvalResourceDecision": "explicitDeny"}]}
                                              for a in kw["ActionNames"]], "IsTruncated": False}
        with self.assertRaisesRegex(ps.PublishError, "no result for .*SKILL.md"):
            self.run_verify(Short())

    def test_explicit_deny_is_a_pass(self):
        self.run_verify(FakeIam({"s3:PutObject": "explicitDeny", "s3:DeleteObject": "explicitDeny"}))

    def test_an_allowed_put_is_refused_naming_the_action(self):
        with self.assertRaisesRegex(ps.PublishError, r"s3:PutObject.*allowed"):
            self.run_verify(FakeIam({"s3:PutObject": "allowed"}))

    def test_an_allowed_delete_is_refused(self):
        with self.assertRaisesRegex(ps.PublishError, r"s3:DeleteObject.*allowed"):
            self.run_verify(FakeIam({"s3:DeleteObject": "allowed"}))

    def test_an_unknown_decision_is_refused(self):
        with self.assertRaisesRegex(ps.PublishError, "s3:PutObject"):
            self.run_verify(FakeIam({"s3:PutObject": "maybe"}))

    def test_the_bucket_policy_is_passed_through_exactly(self):
        policy = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": ROLE},
                             "Action": "s3:GetObject", "Resource": "arn:aws:s3:::skills-bucket/*"}]}, indent=1)
        self.s3.policies = {"skills-bucket": policy}
        iam = FakeIam()
        self.run_verify(iam)
        self.assertIs(type(iam.calls[0]["ResourcePolicy"]), str)
        self.assertEqual(iam.calls[0]["ResourcePolicy"], policy)

    def test_no_bucket_policy_simulates_without_a_resource_policy(self):
        iam = FakeIam()
        self.run_verify(iam)
        self.assertIn(("get_bucket_policy", "skills-bucket"), self.s3.calls)
        self.assertNotIn("ResourcePolicy", iam.calls[0])

    def test_another_bucket_policy_error_is_refused_without_simulating(self):
        self.s3.policy_error = "AccessDenied"
        iam = FakeIam()
        with self.assertRaisesRegex(ps.PublishError, "AccessDenied"):
            self.run_verify(iam)
        self.assertEqual(iam.calls, [])

    def test_a_simulation_that_fails_is_refused(self):
        with self.assertRaisesRegex(ps.PublishError, "AccessDenied"):
            self.run_verify(FakeIam(error="AccessDenied"))

    def test_paged_results_are_all_read(self):
        iam = FakeIam(page=1)
        self.run_verify(iam)  # 2 actions x 4 resources, one per page: stopping early would call results missing
        self.assertEqual([c.get("Marker") for c in iam.calls], [None, "1", "2", "3", "4", "5", "6", "7"])
        late = FakeIam(page=1, extra=[{"EvalActionName": "s3:PutObject", "EvalResourceName": self.resource,
                                       "EvalDecision": "allowed"}])
        with self.assertRaisesRegex(ps.PublishError, r"s3:PutObject.*allowed"):  # on page 9, the last
            self.run_verify(late)
        self.assertEqual(len(late.calls), 9)

    def test_a_missing_result_for_an_action_is_refused(self):
        for action in ("s3:PutObject", "s3:DeleteObject"):
            with self.assertRaisesRegex(ps.PublishError, action, msg=action):
                self.run_verify(FakeIam(drop=[action]))

    def test_the_content_check_still_runs(self):
        self.s3.objects[("skills-bucket", self.uri.split("/", 3)[3] + "references/rules.md")] = b"tampered"
        with self.assertRaises(ps.ReadBackError):
            self.run_verify(FakeIam())

    def test_a_role_without_an_iam_client_is_refused(self):
        with self.assertRaises(ps.PublishError):
            quiet(ps.verify, self.s3, self.uri, execution_role_arn=ROLE)

    def test_verify_without_a_role_does_not_simulate(self):
        iam = FakeIam({"s3:PutObject": "allowed"})
        quiet(ps.verify, self.s3, self.uri, iam=iam)
        quiet(ps.verify, self.s3, self.uri)  # the two-argument form promote_harness.py calls
        self.assertEqual(iam.calls, [])

    def test_cli_exit_codes(self):
        for iam, want in ((FakeIam({"s3:PutObject": "allowed"}), 4), (FakeIam({"s3:DeleteObject": "allowed"}), 4),
                          (FakeIam(), 0)):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = ps.main(["verify", "--uri", self.uri, "--execution-role-arn", ROLE], s3=self.s3, iam=iam)
            self.assertEqual(rc, want, iam.decisions)
            self.assertEqual(iam.calls[0]["PolicySourceArn"], ROLE)

    def test_cli_verify_without_the_flag_builds_no_iam_client(self):
        # boto3 is a bare stub module in these tests: building any client would raise.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ps.main(["verify", "--uri", self.uri], s3=self.s3), 0)


class CliTest(unittest.TestCase):
    def test_main_publish_prints_the_desired_skills_entry(self):
        d = make_skill()
        s3 = FakeS3(buckets=("harness-skills-111122223333-us-east-1",))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = ps.main(["publish", "--skill", "ui-testing", "--skill-dir", d, "--account", "111122223333",
                          "--region", "us-east-1"], s3=s3)
        self.assertEqual(rc, 0)
        line = [l for l in out.getvalue().splitlines() if l.startswith("DESIRED skills: ")][0]
        entry = json.loads(line[len("DESIRED skills: "):])
        self.assertEqual(entry, [{"s3": {"uri": f"s3://harness-skills-111122223333-us-east-1/skills/ui-testing/{independent_tree_hash(d)}/"}}])

    def test_main_exit_codes(self):
        d = make_skill()
        for s3, want in ((LyingS3(buckets=("b",)), 5), (FakeS3(buckets=()), 4)):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = ps.main(["publish", "--skill", "ui-testing", "--skill-dir", d, "--bucket", "b"], s3=s3)
            self.assertEqual(rc, want)


if __name__ == "__main__":
    unittest.main()
