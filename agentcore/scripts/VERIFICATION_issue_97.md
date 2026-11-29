# Issue #97 Verification — the install path waits for a final status and has one region source

> 4a and 4b are **pending live**. A real `CreateHarness` and a real `agentcore deploy` need the owner's yes.

## Why
**1. `app/ui-test-agent/deploy_harness.py` reported success on a failed or slow create.**
- After `create_harness` it polled `list_harnesses` 30 times, 2 s apart (60 s), and only for `READY`.
- It never recognised `CREATE_FAILED`. A failed create was polled for the full 60 s.
- On timeout it printed a warning and returned `None`, and `__main__` still exited 0.
- For scale, an update of the same harness took 223–238 s (`tighten_harness_config.py`, 2026-11-27).
- A re-run created a second harness, because nothing checked whether one already existed.

**2. The region had four sources, and they disagreed:**

| Source | Region (before) | What it controls |
|---|---|---|
| `agentcore/aws-targets.json` | `us-east-1` | the stack env of every `agentcore deploy` stack (`agentcore/cdk/bin/cdk.ts`: `region: target.region`) |
| `app/ui-test-agent/deploy.sh` | `${AWS_REGION:-us-west-2}` | the banner only; `agentcore deploy` does the deploy |
| `--region` defaults in `agentcore/scripts/*.py` and `deploy_harness.py` | `us-east-1` | each script's client |
| `app/ui-test-agent/invoke.py` (`--region` and `invoke_test_agent(region=...)`) | `us-west-2` | the invoke client |

## What changed
- **`app/ui-test-agent/deploy_harness_spec.json` (new)** is the single source for the script. It holds:
  - the `HarnessStatus` enum from botocore 1.43.120, split into ready (`READY`), failed (`CREATE_FAILED`,
    `UPDATE_FAILED`, `DELETE_FAILED`, `DELETING`) and pending (`CREATING`, `UPDATING`);
  - the poll interval (10 s) and timeout (900 s);
  - the aws-targets file, its region pattern, and the RoleArn pattern;
  - the exit codes: 0 ready, 2 badInput, 3 failed, 4 timeout, 5 awsError.

  The script and the tests both load it. A test checks that the script holds no copy of a status name, of the
  timeout or interval, or of a non-zero exit code.
- **`deploy_harness.py`:**
  - It polls until a final status, and exits 0 only on `READY`.
  - A status outside the enum keeps the wait going and prints a warning. It can never exit 0 by itself.
  - A harness that is not listed yet (right after create) keeps the wait going.
  - It reads every `ListHarnesses` page (`nextToken`). If `UITestAgentHarness` already exists, it is not created
    again: its status is reported and waited on. So a re-run after a timeout keeps waiting.
  - On a failed status it prints `GetHarness`'s `failureReason`, best effort. The wait itself still needs only
    `ListHarnesses` and `CreateHarness`, as before.
  - The default `--region` comes from `agentcore/aws-targets.json`. It must name one region for every target.
  - It refuses a bad `--role-arn` or `--region`, and an unreadable or ambiguous aws-targets file, before any AWS
    call.
  - `main(argv, client, clock, sleep)` takes injected dependencies. `boto3` is imported only when no client is
    given.
  - Kept as before: the CLI (`--role-arn`, `--region`), the create request (name, prompt, tools, limits), the READY
    lines, and `deploy_harness(region, role_arn)`, which returns the summary on READY and `None` otherwise.
- **`deploy.sh`:**
  - The region is read from `agentcore/aws-targets.json`, through `deploy_harness.target_region()`, so the file has
    one parser.
  - If `AWS_REGION` or `AWS_DEFAULT_REGION` is set to another region, it refuses before the banner and before
    `agentcore` runs.
  - It exports `AWS_REGION` set to the aws-targets region for the CLI.
- **`invoke.py`:** the `--region` default and the `invoke_test_agent(region=...)` default change from `us-west-2` to
  `us-east-1`. The region scan pins both to aws-targets.json.

## Pre-merge checks (2026-11-28, offline, on `main@c839d7c` + this change)

**Re-run (2026-11-29, offline, on `main@eb6f13d` + this change):** `test_deploy_harness` 45/45 pass and `mutate_deploy_harness.py` kills 28/28 mutants on Python 3.14.7 and 3.12.12; `hooks/pre-commit` passes on the 7 files. `deploy_harness.py`, `deploy.sh` and `invoke.py` are unchanged between `c839d7c` and `eb6f13d`, so the change applies as-is.

**Tests:** `test_deploy_harness`, 45 tests, all pass on Python 3.14.7, 3.12 and 3.9.6. 3.9.6 is macOS's
`/usr/bin/python3`, which is what `deploy.sh`'s `python3` can be on a stock Mac. Each run takes about 3 s, because
the 900 s wait runs on a fake clock. Run them with:

```bash
cd app/ui-test-agent && python3 -B -m unittest test_deploy_harness
```

- **The wait** (fake client, fake clock, fake sleep):
  - READY exits 0. READY exactly at the 900 s deadline exits 0. READY 1 s after it is a timeout.
  - `CREATE_FAILED` exits 3, before the timeout, with the failure reason. Every failed status exits 3.
  - `CREATING` past the timeout exits 4. The fake clock reads exactly 900 s, no sleep is longer than the interval,
    and the wall time is under 5 s.
  - The last sleep is cut to the deadline.
  - "Not listed yet" and an unknown status keep the wait going.
  - An AWS error exits 5.
- **An existing harness:**
  - READY exits 0 with no create, and the same holds when the harness is on the second page.
  - `UPDATING` is waited on, and `CREATE_FAILED` is not re-created.
  - A re-run after a timeout ends READY, with one create in total.
- **Inputs:**
  - A bad role ARN, a bad region, or a missing `--role-arn` is refused with no AWS call.
  - `--help` exits 0 and prints every exit code from the spec.
  - The default region equals aws-targets.json's, and follows a temp file's `eu-west-1`.
  - Six unusable aws-targets files are refused: not JSON, empty, not a list, two regions, no region, bad region.
    A missing file is refused too.
- **The CLI** runs `deploy_harness.py` as `__main__` with a fake `boto3` and a fake clock on `PYTHONPATH`:
  - READY exits 0, `CREATE_FAILED` exits 3, and stuck `CREATING` exits 4.
  - An existing harness gets no `create_harness`.
  - The client region is aws-targets.json's (a temp `eu-west-1`), or `--region` when it is given.
- **The region scan** covers `agentcore/scripts/*.py` and `app/ui-test-agent/*.py`, minus `test_*.py` and
  `mutate_*.py`, which hold other regions on purpose.
  - It read 12 files, saw 8 `--region` arguments, and found 13 region-shaped string literals. All of them are
    `us-east-1`, which is aws-targets.json's region.
  - A `--region` default must be either a literal equal to that region or `deploy_harness.target_region()`.
  - The scan raises if it reads 0 files or sees 0 `--region` arguments. A meta-test plants each kind of
    disagreement and checks that it is reported.
- **`deploy.sh`** runs in a temp tree with a fake `agentcore` on `PATH` and a clean environment:
  - It reads the temp aws-targets.json's `eu-west-1`, and passes `AWS_REGION=eu-west-1` to the CLI.
  - A disagreeing `AWS_REGION` or `AWS_DEFAULT_REGION` is refused, with no banner and no `agentcore` call.
  - An agreeing value proceeds.
  - Two regions, an empty list, or a bad region is refused.
  - The script names no region-shaped literal.

**Red first, on the untouched base** (the new test file and spec added to a copy of `main@c839d7c`): 36 of 45 tests
red, with the same set by name on 3.14 and 3.12.
- **Behaviour reds:**
  - **Wait:** `CREATE_FAILED` exited 0, and stuck `CREATING` exited 0 after 30 polls.
  - **Existing harness:** an existing harness got a second `create_harness`.
  - **Region:** the client region stayed `us-east-1` when aws-targets.json said `eu-west-1`.
  - **`deploy.sh`:** the banner said `Region: us-west-2`. It ran `agentcore` despite a disagreeing `AWS_REGION` or
    `AWS_DEFAULT_REGION`, and despite an unusable aws-targets.json.
  - **Scan:** it found `invoke.py:28` and `invoke.py:219` (`us-west-2`).
  - **Constants:** the script held the literal `"READY"`.
- **Interface reds:** the injected-dependency tests errored, because the base has no `main`, `target_region`,
  `TARGETS` or `POLL`, and `deploy_harness()` takes no client.
- **Green on base, as expected (9):**
  - READY exits 0;
  - an explicit `--region` is honoured;
  - an agreeing `AWS_REGION` proceeds;
  - the 3 spec checks and the 3 scan meta-tests, which test new files.

**Mutation:** `mutate_deploy_harness.py` applies 28 mutants, and all 28 are killed on both 3.14 and 3.12. Each
mutant runs in a fresh temp copy with `-B` and `PYTHONDONTWRITEBYTECODE=1`, and the harness checks that no
`__pycache__` appeared.
- **The wait:** the FAILED check dropped; the timeout shortened in code; exit 0 on timeout; no sleep; the last
  sleep not cut; an unknown status taken as READY; an AWS error exiting 0; `__main__` dropping the exit code.
- **An existing harness:** re-created when it exists; only the first ListHarnesses page read.
- **Inputs and region:** a hard-coded default region; an explicit `--region` ignored; ambiguous targets, a bad role
  ARN, or a bad region accepted.
- **`deploy.sh`:** a hard-coded region; no refusal; `AWS_DEFAULT_REGION` ignored; no export; it continues on
  unreadable targets.
- **The spec:** the timeout shortened; `DELETING` dropped; the timeout exit code set to 0.
- **The scan's own guards:** the zero-file guard, the zero-argument guard, and any non-literal default accepted.
- **`invoke.py`:** either default back to `us-west-2`.

**API shape** (botocore 1.43.120 model, `bedrock-agentcore-control` 2023-06-05, read as JSON):
- `HarnessStatus` = `CREATING, CREATE_FAILED, UPDATING, UPDATE_FAILED, READY, DELETING, DELETE_FAILED`.
- `ListHarnesses` is paginated (`nextToken`), and `HarnessSummary` carries `status`.
- `CreateHarnessRequest` requires `harnessName` and `executionRoleArn`. The request's other fields are unchanged and
  are members of the model.
- `GetHarness` returns `failureReason`.
- `RoleArn` pattern is `arn:aws(-[^:]+)?:iam::([0-9]{12})?:role/.+`.

**`hooks/pre-commit`:** run offline on the 7 changed files, staged in a scratch git repo. It listed all 7 and
passed ("No PII or secrets detected", exit 0). A planted 12-digit number and a home-directory path in an 8th
file turned it red (`BLOCKED: 2`), so the pass is not a scan of nothing.

**Not verified offline:**
- Which region `agentcore deploy` uses. The repo shows the CDK stacks take aws-targets.json's region. Whether the CLI
  makes its own SDK calls, and which region they use, is not visible here. That is 4b.
- How long a create takes. The 900 s timeout comes from the measured 223–238 s update, not from a measured create.
  That is 4a.
- Whether `CreateHarness` refuses a duplicate name. The script checks first and does not rely on it.

## 4a. Pending live: `deploy_harness.py` against AWS
1. **Read-only, project region.** The live `UITestAgentHarness` exists, so the script must report it and not create
   one.
   ```bash
   aws bedrock-agentcore-control list-harnesses --region us-east-1 \
     --query "harnesses[?harnessName=='UITestAgentHarness'].[harnessId,status]"     # before: one row
   cd app/ui-test-agent
   env -u AWS_REGION -u AWS_DEFAULT_REGION python3 deploy_harness.py --role-arn <EXECUTION_ROLE_ARN>; echo "exit=$?"
   aws bedrock-agentcore-control list-harnesses --region us-east-1 \
     --query "harnesses[?harnessName=='UITestAgentHarness'].[harnessId,status]"     # after: the same one row
   ```
2. **A throwaway create, in a region with no `UITestAgentHarness`.** This gives the first measured create time.
   ```bash
   aws bedrock-agentcore-control list-harnesses --region us-west-2 \
     --query "harnesses[?harnessName=='UITestAgentHarness']"                         # must be []
   START=$(date +%s)
   python3 deploy_harness.py --region us-west-2 --role-arn <EXECUTION_ROLE_ARN>; echo "exit=$? elapsed=$(( $(date +%s) - START )) s"
   python3 deploy_harness.py --region us-west-2 --role-arn <EXECUTION_ROLE_ARN>; echo "exit=$?"   # re-run
   aws bedrock-agentcore-control list-harnesses --region us-west-2 \
     --query "harnesses[?harnessName=='UITestAgentHarness'].harnessId"               # exactly one
   aws bedrock-agentcore-control delete-harness --region us-west-2 --harness-id <HARNESS_ID>
   ```
3. **Optional failure path.** Use a role ARN that does not exist, in the same throwaway region:
   ```bash
   python3 deploy_harness.py --region us-west-2 --role-arn arn:aws:iam::<ACCOUNT_ID>:role/does-not-exist; echo "exit=$?"
   ```
   Then delete the harness if one was created.

| Criterion | Pass when |
|---|---|
| Existing harness | Step 1 prints `already exists`, then `✅ Harness READY`; exit 0; the harness ID is the same before and after |
| Create to READY | Step 2 exits 0 and prints `✅ Harness READY`. Record the elapsed seconds. If they exceed 600 (two thirds of the timeout), raise `poll.timeoutSeconds` |
| Re-run | Exit 0 with `already exists`; still exactly one harness |
| Failure path | Exit 3 (async `CREATE_FAILED`, with `failureReason`) or exit 5 (synchronous `ValidationException`). Never 0. Record which |

**Cost:** no invoke is made. An idle harness's cost was not measured; it is deleted at the end of step 2 or 3.

## 4b. Pending live: `deploy.sh` and the region `agentcore deploy` uses
`./deploy.sh` runs a real `agentcore deploy` of the Runtime stack. It needs the owner's yes.
```bash
cd app/ui-test-agent
AWS_REGION=us-west-2 ./deploy.sh; echo "exit=$?"          # refusal, exit 1, agentcore not run
env -u AWS_REGION -u AWS_DEFAULT_REGION ./deploy.sh; echo "exit=$?"
aws cloudformation describe-stacks --region us-east-1 --stack-name AgentCore-uitestagent-default \
  --query "Stacks[0].[StackStatus,LastUpdatedTime]"
aws cloudformation describe-stacks --region us-west-2 --stack-name AgentCore-uitestagent-default   # expect: does not exist
```

| Criterion | Pass when |
|---|---|
| Refusal | Exit 1, the message names both regions, and no `agentcore` output appears |
| Deploy region | The banner says `Region: us-east-1`, and the `us-east-1` stack's `LastUpdatedTime` is this run |
| No other region | No `AgentCore-uitestagent-default` stack in `us-west-2` |
| Manual grants survive | The `agentcore deploy` updates the stack that owns the shared harness execution role. Afterwards, re-run feature-53's `owner-commands-feature53.sh verify-4` (`DenyHarnessLockWrites` still denies `locks/*`), and confirm the role's manual inline policies (`BrowserAccess`, `QaReportsS3Write`, `QaLoginSecretAccess`, …) are all still present |

## Results

### 4a — live, 2026-11-29 (`deploy_harness.py` as merged in #98, `main@f98e75e`; Python 3.14.7, boto3 1.43.120)

**4a PASS** — all three steps of the 4a plan above.

| Step | Region | Result | Evidence |
|---|---|---|---|
| 1. Read-only run | us-east-1 | **PASS** | With `AWS_REGION` and `AWS_DEFAULT_REGION` unset, it printed `Region: us-east-1` (taken from `aws-targets.json`), then `already exists (UITestAgentHarness-zIefA987hf, READY); not creating a second one`, then `✅ Harness READY`, and exited 0. The harness ID was the same before and after. |
| 2. Throwaway create, re-run, delete | us-west-2 | **PASS** | The baseline had 0 harnesses and 0 agent runtimes. The first run went `CREATING` → `READY` and exited 0, taking **237 s** to reach READY (inside the 900 s budget; the old 60 s poll would have reported a timeout here). The re-run printed `already exists … not creating a second one` and exited 0, leaving exactly one harness ID. `delete-harness` then removed the harness and its runtime within 216 s, after which `ListHarnessEndpoints` returned `ResourceNotFoundException`. |
| 3. Failure path, role `…:role/does-not-exist` | us-west-2 | **PASS** | `CreateHarness` was refused synchronously (`ValidationException: Role validation failed …`). The script exited **5** (awsError), not 0, after 1 s, and nothing was created. |

**What a create spawns, and what the delete removed** (CloudTrail management events, us-west-2):

| Time (UTC) | Event | Caller |
|---|---|---|
| 11:39:54 | `CreateHarness` | the IAM user |
| 11:39:54–55 | `CreateMemory`, `CreateAgentRuntime`, `CreateWorkloadIdentity` | invoked by bedrock-agentcore |
| 11:44:42 | `DeleteHarness` | the IAM user |
| 11:44:42–43 | `DeleteMemory`, `DeleteAgentRuntime` | invoked by bedrock-agentcore |
| 11:47:57 | `DeleteWorkloadIdentity` | invoked by bedrock-agentcore |
| 11:49:40 | `CreateHarness` (step 3) | the IAM user; `ValidationException` |

**Final state of us-west-2:** 0 harnesses, 0 agent runtimes, 0 memories, 0 workload identities.

**Cost:** the script never calls `InvokeHarness`, so no model tokens and no browser or code-interpreter sessions were used. The harness existed for 4 min 48 s (11:39:54–11:44:42). Billed cost wasn't measured, because Cost Explorer lags about 24 h.

**Notes:**
- A harness delete removes four resources, not one: the harness, its runtime, its managed memory, and a workload identity. The workload identity goes last, about 3 min after `DeleteHarness`. So a cleanup check should list all four, not only `ListHarnesses`.
- Before the step 1 PASS, a first attempt exited **2** (badInput). The operator's zsh had mangled the role ARN, because `$A:role` applies zsh's `:r` modifier. The script refused the ARN before making any AWS call, which is the input check working as designed.

### 4b — pending live

`./deploy.sh` and the region the `agentcore deploy` stack lands in are not run yet. They're out of scope for this item.
