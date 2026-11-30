#!/usr/bin/env python3
"""Mutation check for publish_skill.py and promote_harness.py (run from agentcore/scripts: python3 mutate_release.py).
Each mutant is applied to a copy of this directory and judged by both test suites; a survivor exits 1."""
import os, pathlib, shutil, subprocess, sys, tempfile
HERE = pathlib.Path(__file__).resolve().parent
PS, PH = "publish_skill.py", "promote_harness.py"
M = [
 (PS, "symlinked file allowed", "            if stat.S_ISLNK(mode):\n                raise PublishError(f\"{p} is a symlink\")\n", ""),
 (PS, "empty dir allowed", "        if not dirs and not names and os.path.normpath(root) != os.path.normpath(skill_dir):", "        if False:"),
 (PS, "unsorted entries", '    files.sort(key=lambda f: f[0].encode("utf-8"))', "    pass"),
 (PS, "no path/digest separator", '"entry": "{path}\\u0000{sha256}\\n"', None),
 (PS, "SKILL.md not required", "        if req not in by_path:", "        if False:"),
 (PS, "frontmatter name not checked", "    if names != [skill]:", "    if False:"),
 (PS, "size cap off", '    if size > SPEC["skills"]["maxBytes"]:', "    if False:"),
 (PS, "listing stops at page 1", "        if not page.get(\"IsTruncated\"):\n            return out", "        return out"),
 (PS, "extra key allowed", "    if extra:\n", "    if False:\n"),
 (PS, "existing bytes not compared", "        if hashlib.sha256(_get(s3, bucket, key)).hexdigest() != want[path]:", "        if False:"),
 (PS, "overwrite allowed", 'Body=data, IfNoneMatch="*",', "Body=data,"),
 (PS, "no checksum", "                          ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode())", "                          )"),
 (PS, "re-uploads what exists", "    missing = [(p, d, b) for p, d, b in files if prefix + p not in existing]", "    missing = files"),
 (PS, "no read-back", "    got = _read_back(s3, bucket, prefix, want)", "    got = tree"),
 (PS, "read-back skips digests", "        if digest != want[path]:", "        if False:"),
 (PS, "read-back skips the key set", "    if got_paths != sorted(want):", "    if False:"),
 (PS, "dry run writes", "    if dry_run:\n        print(\"— dry run: nothing written\", flush=True)\n        return uri", "    if False:\n        return uri"),
 (PS, "uri accepts any tail", "    if not m or not TREE.match(m.group(3)):", "    if not m:"),
 (PS, "verify trusts an empty prefix", "    if not entries or got != tree:", "    if got != tree:"),
 (PS, "read-back exits 4", "        return 5", "        return 4"),
 (PH, "trusts the 200", "    return wait_ready(control, hid, name, version, clock=clock, sleep=sleep)", "    return control.get_harness_endpoint(harnessId=hid, endpointName=name)[\"endpoint\"]"),
 (PH, "READY on any version", '        if status in STATES["ready"] and str(live) == version:', '        if status in STATES["ready"]:'),
 (PH, "failed state ignored", '        if status in STATES["failed"]:', "        if False:"),
 (PH, "no timeout", "        if clock() >= deadline:", "        if False and clock() >= deadline:"),
 (PH, "version not checked", '    if st != "READY":', "    if False:"),
 (PH, "version pattern off", '    if not re.match(SPEC["versionPattern"], str(version or "")):', "    if False:"),
 (PH, "promote without a canary", "    if not _serving(get_endpoint(control, hid, cname), version):", "    if False:"),
 (PH, "previous = target", '    previous = str(live["liveVersion"]) if live and live.get("liveVersion") else None', '    previous = str(live.get("targetVersion")) if live else None'),
 (PH, "promote rewrites an equal live", "    if _serving(live, version):\n        print(f\"— {lname} already serves", "    if False:\n        print(f\"— {lname} already serves"),
 (PH, "rollback without a previous", "    if not parsed or not parsed[1]:", "    if not parsed:"),
 (PH, "rollback ignores a hand-moved live", '    if str(live.get("liveVersion")) != recorded:', "    if False:"),
 (PH, "rollback goes to the recorded current", "    return _move(control, hid, lname, live, previous, live_description(previous, recorded,", "    return _move(control, hid, lname, live, recorded, live_description(recorded, previous,"),
 (PH, "dry run writes", '    if dry_run:\n        print("— dry run: nothing written", flush=True)\n        return ep', "    if False:\n        return ep"),
 (PH, "SDK version gate off", "    if have < tuple(int(x) for x in SPEC[\"minBoto3\"].split(\".\")):", "    if False:"),
 (PH, "SDK model gate off", "    if missing:\n        print(f\"ERROR: this SDK's model lacks", "    if False:\n        print(f\"ERROR: this SDK's model lacks"),
 (PH, "by not capped", '    by = (by or "manual").strip()[:128]', '    by = (by or "manual").strip()'),
 (PS, "S1: allowed decision accepted", 'DENIED = ("implicitDeny", "explicitDeny")', 'DENIED = ("implicitDeny", "explicitDeny", "allowed")'),
 (PS, "S1: explicitDeny refused", 'DENIED = ("implicitDeny", "explicitDeny")', 'DENIED = ("implicitDeny",)'),
 (PS, "S1: DeleteObject not simulated", 'WRITE_ACTIONS = ("s3:PutObject", "s3:DeleteObject")', 'WRITE_ACTIONS = ("s3:PutObject",)'),
 (PS, "S1: ResourcePolicy dropped", '        kw["ResourcePolicy"] = policy', '        pass'),
 (PS, "S1: NoSuchBucketPolicy refused", '        if _code(e) == "NoSuchBucketPolicy":', '        if False:'),
 (PS, "S1: other bucket-policy error ignored", '        if _code(e) == "NoSuchBucketPolicy":', '        if True:'),
 (PS, "S1: pagination ignored", '            if not resp.get("IsTruncated"):\n                break', '            break'),
 (PS, "S1: simulation error swallowed", '        raise PublishError(f"can\'t simulate {role_arn} ({_code(e)}); needs iam:SimulatePrincipalPolicy") from None', '        pass'),
 (PS, "S1: missing result accepted", '    if unanswered:', '    if False:'),
 (PS, "S1: resource is the whole bucket", '    resource = f"arn:aws:s3:::{bucket}/{prefix}*"', '    resource = f"arn:aws:s3:::{bucket}/*"'),
 (PS, "4a: ResourceSpecificResults ignored", '        per = r.get("ResourceSpecificResults") or [{', '        per = None or [{'),
 (PS, "4a: the top-level decision judges every resource", '            where, d = x.get("EvalResourceName"), x.get("EvalResourceDecision")', '            where, d = x.get("EvalResourceName"), r.get("EvalDecision")'),
 (PS, "S1: role check skipped", '        check_role_cannot_write(s3, iam, bucket, prefix, execution_role_arn, keys=keys)', '        pass'),
 (PS, "S1: role without iam accepted", '        if iam is None:\n            raise PublishError("--execution-role-arn needs an iam client to simulate the role")', '        if iam is None:\n            return got'),
 (PS, "S1: content check skipped with a role", '    if not entries or got != tree:', '    if not execution_role_arn and (not entries or got != tree):'),
 (PS, "S1: CLI drops the role", 'verify(s3, args.uri, iam=iam, execution_role_arn=args.execution_role_arn or None)', 'verify(s3, args.uri, iam=iam)'),
 (PS, "S1: object keys not simulated", '    resources = [resource] + [f"arn:aws:s3:::{bucket}/{k}" for k in sorted(keys)]', '    resources = [resource]'),
 (PS, "S1: keys not handed to the check", ', execution_role_arn, keys=keys)', ', execution_role_arn)'),
 (PS, "S1: missing per-key result accepted", '    unanswered = [f"{a} on {res}" for a in WRITE_ACTIONS for res in resources if (a, res) not in answered]', '    unanswered = [a for a in WRITE_ACTIONS if a not in decisions]'),
 (PH, "M1: no report needed", '    if canary_report is None:\n        raise Refused("pass --canary-report', '    if False:\n        raise Refused("pass --canary-report'),
 (PH, "M1: report not checked", "    check_canary_report(canary_report, version)\n", ""),
 (PH, "M1: UNKNOWN accepted", '    if not overall or overall in rule["overallNot"]:', "    if not overall:"),
 (PH, "M1: pass fields unchecked", "            if not isinstance(p, dict) or p.get(field) != want:", "            if not isinstance(p, dict):"),
 (PH, "M1: empty passes accepted", "    if not isinstance(passes, list) or not passes:", "    if not isinstance(passes, list):"),
 (PH, "M1: no page floor", '    if not isinstance(pages, int) or isinstance(pages, bool) or pages < rule["minPagesTested"]:', "    if not isinstance(pages, int):"),
 (PH, "M1: floor off by one", 'pages < rule["minPagesTested"]:', 'pages <= rule["minPagesTested"]:'),
 (PH, "M1: missing qualifier accepted", "    if qualifier is None:\n", "    if False:\n"),
 (PH, "M1: any qualifier accepted", '    if qualifier != rule["qualifier"]:', "    if False:"),
 (PH, "M1: null harnessVersion accepted", "    if ran is None:\n", "    if False:\n"),
 (PH, "M1: another version accepted", "    if version is not None and str(ran) != str(version):", "    if False:"),
 (PH, "M1: version not handed to the check", "    check_canary_report(canary_report, version)", "    check_canary_report(canary_report)"),
 (PH, "M2: skill not checked", "    check_pinned_skill(control, hid, version, verify_uri)", "    pass"),
 (PH, "M2: reads the latest, not vN", "    skills = control.get_harness(harnessId=hid, harnessVersion=version)", "    skills = control.get_harness(harnessId=hid)"),
 (PH, "M2: no skill is fine", '    if len(skills) < rule["atLeast"]:', "    if False:"),
 (PH, "M2: git source accepted", '        if kinds != ["s3"]:', '        if "s3" not in kinds and "git" not in kinds:'),
 (PH, "M2: any s3 uri", '        if not re.match(rule["uriPattern"], uri):', "        if False:"),
 (PH, "M2: verify skipped", "            verify_uri(uri)\n", "            pass\n"),
 (PH, "M2: verify failure ignored", '            raise Refused(f"v{version}\'s skill failed verify', '            return None  # f"v{version}\'s skill failed verify'),
]
SPECF = "harness_release_spec.json"
REPO = HERE.parent.parent
killed, survived = 0, []
with tempfile.TemporaryDirectory() as tmp:
    mirror = pathlib.Path(tmp) / "repo"
    shutil.copytree(REPO, mirror, ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", "cdk.out"))
    d = mirror / "agentcore" / "scripts"
    for f, name, a, b in M:
        target = d / (SPECF if b is None else f)
        src = target.read_text()
        a2, b2 = (('"entry": "{path}\\u0000{sha256}\\n"', '"entry": "{path}{sha256}\\n"') if b is None else (a, b))
        assert src.count(a2) == 1, (name, src.count(a2))
        target.write_text(src.replace(a2, b2))
        try:
            r = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_publish_skill", "test_promote_harness"],
                               cwd=d, capture_output=True, text=True, timeout=30,
                               env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            k, how = r.returncode != 0, ""
        except subprocess.TimeoutExpired:
            k, how = True, " (hang: a CI timeout would catch it)"
        finally:
            target.write_text(src)
        killed += k
        if not k:
            survived.append(name)
        print(f"{'killed  ' if k else 'SURVIVED'} {name}{how}")
    base = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_publish_skill", "test_promote_harness"],
                          cwd=d, capture_output=True, text=True)
print(f"{killed}/{len(M)} killed; baseline rc={base.returncode}")
sys.exit(1 if survived or base.returncode else 0)
