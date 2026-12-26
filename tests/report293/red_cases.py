"""Stateful second-failure scenarios. Only the mock can see an issue body."""
from pathlib import Path
import json
import subprocess
import yaml


def replay_red(root, candidate, summary, chosen, env):
    # Preserve only the calls needed by these scenarios. Fail on closure.
    (root / "gh").write_text("""#!/bin/bash
set -eu
echo "$1 $2" >>calls
case "$1 $2" in
  'label create') ;;
  'issue list') if [[ -f body ]]; then echo 99; fi ;;
  'issue create'|'issue edit') cat issue-body.md > body ;;
  'issue comment')
    if [[ "$4" == '--body-file' ]]; then
      cat "$5" >> comments
    else
      echo "$5" >> comments
    fi ;;
  *) exit 50 ;;
esac
""")
    path = Path(".github/workflows/install-smoke.yml")
    current = subprocess.check_output([
        "git", "show", "f4707793ffbeb8d4d8f35246724a337b1151b44d:" + str(path)
    ])
    flows = {"f470779": yaml.safe_load(current), "summary-only": candidate}
    dest = root / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(current)
    subprocess.run(["patch", "--silent", "--fuzz=0", "-p1"], cwd=root,
                   input=Path("append.patch").read_bytes(), check=True)
    flow = yaml.safe_load(dest.read_text())
    assert flow["jobs"]["smoke"] == candidate["jobs"]["smoke"]
    assert flow[True] == candidate[True]
    assert flow["jobs"]["report"]["if"] == candidate["jobs"]["report"]["if"]
    flows["append"] = flow

    def run(name, week, package):
        item = dict(name=package, version="1", stage="install", type="zip",
                    size=100, detail="windows-x64 fixture")
        data = dict(mode="core-rotation", week=week, tested=1, missing=[],
                    results=[item], failed=[item])
        report = root / "install-report.json"
        report.write_text(json.dumps(data))
        before = report.read_bytes()
        for file in ("calls", "summary", "comments"):
            (root / file).write_text("")
        job = flows[name]["jobs"]["report"]
        for script in (summary, job["steps"][-1]["run"]):
            subprocess.run(["/bin/bash", "-e", "-c", script], cwd=root,
                           env=env, stdout=subprocess.DEVNULL, check=True)
        assert report.read_bytes() == before
        text = (root / "summary").read_text()
        assert package in text
        if name == "summary-only":
            assert f"**{package}**" in text and "1 failed, 0 missing" in text
        calls = (root / "calls").read_text().splitlines()
        assert "issue close" not in calls
        return calls

    a, = set(chosen("core-rotation", "", 1)[0]) - {"kubectl"}
    b, = set(chosen("core-rotation", "", 2)[0]) - {"kubectl"}
    assert a != b
    body = root / "body"
    for scope in ("previous-bucket", "previous-arch"):
        for name in flows:
            body.unlink(missing_ok=True)
            if scope == "previous-bucket":
                assert "issue create" in run("f470779", 1, a)
                assert a in body.read_text()
            else:
                # Current producer only emits x64. Seed earlier ARM64 evidence
                # explicitly for the same package to test loss across arches.
                body.write_text(f"Unresolved {b} windows-arm64 install failure")
            previous = body.read_bytes()
            calls = run(name, 2, b)
            kept = body.read_bytes() == previous
            appended = f"**{b}**" in (root / "comments").read_text()
            assert kept == (name != "f470779")
            assert appended == (name == "append")
            if name == "summary-only":
                assert not calls
            if name == "f470779":
                assert "issue edit" in calls and f"**{b}**" in body.read_text()
            print(scope, name, "prior_body_kept", kept, "new_report_comment",
                  appended, "calls", calls)
    body.unlink()
    assert not run("summary-only", 2, b) and not body.exists()
    print("PASS no issue created by summary-only")
