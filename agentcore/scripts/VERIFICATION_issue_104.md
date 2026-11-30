# Verification: WS3, reproducible harness releases (endpoints + a pinned skill)

Date: 2026-11-28, re-based and re-measured 2026-11-30. Base: Harness main `e36856a` (from `c839d7c`; of the 8 files only
`AGENTS.md` moved on main since, and the 3-way merge applies the same 31-line §3.2.5 change with no conflict). Offline only: nothing was published, no endpoint was created, and no
AWS call was made.

## 4a on AWS (rule 5), 2026-11-30 (the owner: "同意 4a 测试")

Run only after W1 (the skills bucket `harness-skills-<acct>-us-east-1`, the execution role read-only on it; the owner's
create + verify passed) and after Harness #103 merged (main `7e60496`), with a runner (`f53/w2-4a/run_4a.py`, not in
this PR). Every client went through a guard that raised before any call outside the step's scope. The runner pinned
the skill tree to #103's `41516200…` and would have refused any other. boto3/botocore 1.43.120 (the spec's minBoto3).

| Step | Result |
|---|---|
| 1. `publish` of `ui-testing` from main `7e60496` (only `put_object` with IfNoneMatch allowed) | 1 put: `s3://harness-skills-<acct>-us-east-1/skills/ui-testing/41516200d73f3d013f3172d3df300a095e034c75c1eb06714ac407e40be417f2/`, read back, tree matches. The only write of the 4a: 1 object version (`SKILL.md`, 8,647 bytes, 04:40:45Z) |
| 2. Idempotent re-run, through an S3 client that refuses any write | "already published; reading it back", same URI, 0 puts (calls: `list_objects_v2`, `get_object`) |
| 3. `verify --execution-role-arn`, first run (04:40Z) | **Refused: "the simulator returned no result" for every resource.** A real bug (below) |
| 3. `verify --execution-role-arn`, after the fix (04:43Z) | Tree re-hashes to the URI. The execution role, with the bucket policy: `s3:PutObject explicitDeny`, `s3:DeleteObject explicitDeny` on `<prefix>*` and on `<prefix>SKILL.md` |
| 4. `promote_harness` through an AgentCore client allowing only `get_*`/`list_*` | `status` rc 0 (no endpoints); `canary --version 12 --dry-run` rc 0 ("create -> v12 … dry run: nothing written"); `promote --dry-run` rc 4 ("canary is not READY on v12"); `rollback --dry-run` rc 4 ("no live endpoint to roll back"). Calls: `list_harnesses`, `list_harness_versions`, `get_harness_endpoint` only |

No endpoint was created, the harness was not changed (still v12), and nothing was deleted.

**The bug the 4a found.** With a `ResourcePolicy` and several `ResourceArns`, the real `SimulatePrincipalPolicy`
answers ONE result per action, named by the policy's resource template (`arn:aws:s3:::${BucketName}/${KeyName}`),
with each requested resource and its own decision in `ResourceSpecificResults`. The offline fake answered one result
per (action, resource), so `check_role_cannot_write` matched no resource and refused, failing closed, never passing
wrongly. Fixed: it reads `ResourceSpecificResults` when present and judges each resource by its own
`EvalResourceDecision` (a template-level deny no longer covers an allowed key).
- Tests: `test_the_real_grouped_shape_with_every_resource_denied_passes` and
  `test_the_grouped_shape_checks_each_resource_not_the_top_decision` were red before the fix;
  `test_the_grouped_shape_missing_a_resource_is_unanswered`.
- Now 73 of 73 on 3.12.12 and 3.14.7.
- Two new mutants (`ResourceSpecificResults` ignored; the top-level decision judges every resource) are killed: 74 of
  74.

## Why
- **A QA run today isn't reproducible.** `UITestAgentHarness` loads its skill from Git, and a Git skill is re-fetched
  from the default branch at every new session; the source has no ref. A named endpoint pins the harness version
  and its snapshot build, but not that skill.
- **So the skill moves to S3, at a prefix named by its own content.** A release is then:
  1. publish the skill;
  2. a new harness version that names the prefix;
  3. `canary`;
  4. a canary QA run;
  5. `promote`.
  `rollback` moves `live` back.

Sources: the commander's 4a findings (`harness-versioning.html`, `harness-skills.html`, `API_HarnessSkillS3Source`),
and the botocore 1.43.120 model, fetched from `boto/botocore@1.43.120`. In that model:
- `HarnessEndpoint` is `{status, liveVersion, targetVersion, description <= 256, failureReason}`, with 7 statuses;
- `HarnessVersion` matches `[1-9][0-9]{0,4}`;
- `HarnessSkillS3Source` is `{uri}`;
- `InvokeHarness` has `qualifier` and an overriding `skills`.

## Files
| File | What |
|---|---|
| `harness_release_spec.json` | The one copy of the rules: endpoint names and states, the version pattern, poll limits, the live description format, the skill bucket and prefix templates, the tree-hash definition, minBoto3 1.43.120 |
| `publish_skill.py` | Tree hash, then upload with `IfNoneMatch='*'` + SHA-256 checksum, then a full read-back before the URI is printed. Refuses a prefix holding other bytes or an extra key. Completes a half-finished publish. Also `verify --uri` |
| `promote_harness.py` | `status`, `canary`, `promote`, `rollback`. Polls to READY *and* `liveVersion` = the version; `*_FAILED` or the 900 s timeout is a failure that says what the endpoint still serves. `promote` needs a READY canary on that version. The live description records what live was *serving* before; `rollback` refuses when live was moved outside the script |
| `test_publish_skill.py`, `test_promote_harness.py` | Stdlib-only. The S3 double refuses what S3 refuses and pages its listing; a lying double changes bytes on read. The endpoint double answers each write with the API's own 200 body and builds only after N reads |
| `mutate_release.py` | 72 mutants, each applied in a full copy of the repo and judged by both suites. Exits 1 on any survivor |
| Review M1 (`promote --canary-report`) | Refuses unless the canary QA report's overall isn't UNKNOWN, every pass is `readonly=ok` and `persona_check=ok`, `pages_tested` meets the spec floor (3), `harness.qualifier` is `canary`, and `harness.harnessVersion` is recorded and equals vN (a null version, with its `unreadable` reason, refuses: otherwise the check would be vacuous). A FAIL with app findings still counts |
| Review M2 (pinned skill) | `GetHarness(harnessVersion=N)`: every skill must be `{s3: {uri}}` on a content-addressed prefix, and `publish_skill.verify` must re-hash it to its name |
| Review S1 (`verify --execution-role-arn`) | `iam:SimulatePrincipalPolicy` for s3:PutObject and s3:DeleteObject, with the bucket policy as ResourcePolicy, on `<prefix>*` **and every object key** (the simulator matches resources literally, so a grant on one key would miss `<prefix>*`). Anything other than a deny, or a missing result, refuses |
| `AGENTS.md` §3.2.5 | Corrected: the S3 skill source is `{uri}`, a directory prefix; it was documented as `{bucket, prefix, versionId}`, which neither SDK model has. Added the pinning and endpoint rules |

## Evidence
| Check | Result |
|---|---|
| Red: both test files on Harness main | 2 errors at import (`publish_skill`, `promote_harness` don't exist) |
| Green: `python3 -m unittest test_publish_skill test_promote_harness`, Python 3.12.12 and 3.14.7 | 70 of 70 on both (44 before the review fixes); on `e36856a` 2026-11-30: 70 of 70; after the 4a fix: 73 of 73 on both |
| Mutation, `python3 mutate_release.py` | 72 of 72 killed (36 before; +17 S1, +19 M1/M2); on `e36856a` 2026-11-30: 72 of 72, 16.4 s; after the 4a fix: 74 of 74 |
| The real `app/ui-test-agent/skills/ui-testing` passes `check_skill` | tree `3bc66b98…` (1 file, 8,544 bytes) |

**Three measurement faults, found and fixed.**
- The first mutation run copied only this directory, so the real-skill test had no `app/`. It now runs in a full repo
  copy.
- One CLI test's `sleep` never advanced its clock, so the "failed state ignored" mutant hung instead of failing. The
  test clock now advances.
- Three mutants first survived. "read-back skips digests" and "read-back skips the key set" were masked by the final
  tree comparison; the tests now require the error to name the object, and treat a vanished or extra key as a
  read-back error. "verify trusts an empty prefix" was not equivalent: a URI whose tree is the hash of zero files
  would pass with an empty listing. Now a test refuses it.

## Not done
- **The skills bucket** (owner decision, IAM): a separate bucket the execution role can only read (preferred), or a
  Deny on `QA_BUCKET/skills/*`.
- **Wiring the harness to the S3 URI** (`wire_skills.py` uses Git today). That's a live UpdateHarness, and comes after
  the bucket exists.
- **Callers using `qualifier="live"`:** the CI role's `harness/<id>/harness-endpoint/*` grant (the live ARN form, read from `get-harness-endpoint`) (the QA session's change) and the
  Ops Console's (the commander's).
- **Live:** no AWS call was made. The local boto3 is 1.43.67, and both scripts refuse anything below 1.43.120.
