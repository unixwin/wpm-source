#!/usr/bin/env python3
"""wpm install smoke test: for a scoped set of packages, run a real
`wpm install` into a throwaway root (seeded with the winuxcmd core, like
a real user's root), verify every declared command link lands in
<root>/bin, and smoke-run each linked command with --version or an
equivalent form (`version --client`, then `--help`: kubectl-class tools
have no --version flag).

The weekly index-health sweep proves the artifact bytes still match the
pin; this proves the packages still INSTALL and START (files mapping,
layout, extractor coverage, a binary that actually launches). Born from
niubash #1313/#1314, where users found install breakage before we did.

Selection modes:
  core          mirrored (wpm-artifacts) + self-hosted (unixwin releases)
                + ESSENTIALS below. Small enough to run every time.
  core-rotation core plus one of ROTATION_BUCKETS name-sorted buckets of
                the remaining catalog, picked by ISO week, so the whole
                catalog is install-tested every ROTATION_BUCKETS weeks.
  changed       package names listed in --changed-file (PR mode).
  list          explicit --packages a,b,c.

Exit code is always 0; results live in the JSON report (the workflow
decides what to gate on) so one bad package never hides the rest.
Failures are classified by stage: install / link / probe.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time
from datetime import date

ROTATION_BUCKETS = 6
ESSENTIALS = ("kubectl", "bsdtar")
# Commands whose binaries have no --version contract (GUI subsystem:
# probing would open a window instead of printing a version).
SKIP_PROBE = {"wpm-gui": "gui binary, no --version contract"}
PROBE_TIMEOUT = 20
SOURCE_TIMEOUT = 120


def is_mirrored(p):
    return any("wpm-artifacts" in u
               for a in p["artifacts"].values() for u in a.get("urls", []))


def is_self_hosted(p):
    return any("github.com/unixwin/" in u and "wpm-artifacts" not in u
               for a in p["artifacts"].values() for u in a.get("urls", []))


def install_timeout(size_bytes):
    # Downloads on CI are fast; extraction of the big tarballs is not.
    return int(min(1200, max(180, 180 + size_bytes / 1_000_000 * 3)))


def select(index, mode, packages_arg, changed_file, week):
    pkgs = {p["name"]: p for p in index["packages"]
            if p.get("artifacts") and "windows-x64" in p["artifacts"]}
    if mode == "list":
        names = [n.strip() for n in packages_arg.split(",") if n.strip()]
    elif mode == "changed":
        with open(changed_file) as fh:
            names = [ln.strip() for ln in fh if ln.strip()]
    else:
        core = sorted(n for n, p in pkgs.items()
                      if is_mirrored(p) or is_self_hosted(p) or n in ESSENTIALS)
        if mode == "core":
            names = core
        else:  # core-rotation
            pool = sorted(n for n in pkgs if n not in core)
            bucket = [n for i, n in enumerate(pool)
                      if i % ROTATION_BUCKETS == week % ROTATION_BUCKETS]
            names = core + bucket
    missing = [n for n in names if n not in pkgs]
    chosen = [(n, pkgs[n]) for n in names if n in pkgs]
    chosen.sort(key=lambda t: t[1]["artifacts"]["windows-x64"].get("size", 0))
    return chosen, missing


def run(cmd, timeout, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
        out = (r.stdout or "") + (r.stderr or "")
        return r.returncode, out
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode("utf-8", "replace")
               if isinstance(e.stdout, bytes) else (e.stdout or ""))
        return None, out + f"\n<timeout after {timeout}s>"


def tail(text, lines=6):
    ls = [ln for ln in text.strip().splitlines() if ln.strip()]
    return " | ".join(ls[-lines:])[:600]


PROBE_FORMS = (("--version",), ("version", "--client"), ("--help",))


def wpm_install(wpm, root, name, size):
    return run([wpm, "-r", root, "-s", "smoke", "install", name,
                "-y", "--no-path"], install_timeout(size or 0))


def test_package(wpm, source_url, work, name, pkg, keep_roots):
    art = pkg["artifacts"]["windows-x64"]
    commands = pkg.get("commands") or []
    res = {"name": name, "version": pkg["version"], "type": art.get("type"),
           "size": art.get("size"), "commands": commands,
           "stage": "pass", "detail": "", "probes": {}}
    root = os.path.join(work, name)
    try:
        rc, out = run([wpm, "-r", root, "source", "add", "smoke", source_url],
                      SOURCE_TIMEOUT)
        if rc != 0:
            res.update(stage="install",
                       detail=f"source add rc={rc}: {tail(out)}")
            return res
        # A real user's root always carries the winuxcmd core (wpm itself
        # ships inside it), and shim-layout packages need its dispatcher
        # in usr/bin: `wpm -r <bare root> install gawk` fails with
        # "winuxcmd.exe not found; shims were not created". Seed the core
        # first so the verdict is about the package, not the bare root.
        if name != "winuxcmd":
            rc, out = wpm_install(wpm, root, "winuxcmd", 4_000_000)
            if rc != 0:
                res.update(stage="install",
                           detail=f"core seed rc={rc}: {tail(out)}")
                return res
            res["seeded_core"] = True
        t0 = time.monotonic()
        rc, out = wpm_install(wpm, root, name, art.get("size"))
        res["install_seconds"] = round(time.monotonic() - t0, 1)
        if rc != 0:
            res.update(stage="install",
                       detail=f"install rc={rc}: {tail(out)}")
            return res
        missing = [c for c in commands
                   if not os.path.isfile(os.path.join(root, "bin", c + ".exe"))]
        if missing:
            res.update(stage="link",
                       detail=f"no bin link for: {', '.join(missing)}")
            return res
        if name in SKIP_PROBE:
            res["probes"] = {"_skipped": SKIP_PROBE[name]}
            return res
        # Probes run in an activated-root environment (the root's bin and
        # usr/bin on PATH, as winux-activate sets up for real users), so a
        # command is judged the way a user would launch it.
        env = dict(os.environ)
        env["PATH"] = (os.path.join(root, "bin") + os.pathsep
                       + os.path.join(root, "usr", "bin") + os.pathsep
                       + env.get("PATH", ""))
        failed_cmds = []
        for cmd in commands:
            link = os.path.join(root, "bin", cmd + ".exe")
            probe = None
            # FFmpeg tools use a single dash for version output.
            forms = (("-version",),) if name == "ffmpeg" else PROBE_FORMS
            for form in forms:
                rc, out = run([link, *form], PROBE_TIMEOUT, env=env)
                first = next((ln.strip() for ln in out.splitlines()
                              if ln.strip()), "")
                probe = {"form": " ".join(form), "rc": rc,
                         "first_line": first[:200], "tail": tail(out, 3)}
                if rc == 0:
                    break
            res["probes"][cmd] = {k: probe[k] for k in ("form", "rc",
                                                        "first_line")}
            if probe["rc"] != 0:
                failed_cmds.append(f"{cmd} (last {probe['form']} "
                                   f"rc={probe['rc']}: {probe['tail']})")
        if failed_cmds:
            res.update(stage="probe",
                       detail="no probe form exited 0: "
                              + "; ".join(failed_cmds))
        return res
    finally:
        if not keep_roots:
            shutil.rmtree(root, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default="index.json")
    ap.add_argument("--source-url", required=True,
                    help="URL wpm should fetch the index from (the index "
                         "under test, e.g. raw URL pinned at the head SHA)")
    ap.add_argument("--wpm", required=True, help="path to wpm.exe")
    ap.add_argument("--mode", default="core-rotation",
                    choices=["core", "core-rotation", "changed", "list"])
    ap.add_argument("--packages", default="")
    ap.add_argument("--changed-file", default="changed.txt")
    ap.add_argument("--week", type=int, default=None,
                    help="ISO week for rotation (default: today)")
    ap.add_argument("--work", default=None,
                    help="parent dir for throwaway roots (default: mkdtemp)")
    ap.add_argument("--out", default="install-report.json")
    ap.add_argument("--keep-roots", action="store_true")
    args = ap.parse_args()

    week = args.week if args.week is not None else date.today().isocalendar()[1]
    with open(args.index) as fh:
        index = json.load(fh)
    chosen, missing = select(index, args.mode, args.packages,
                             args.changed_file, week)
    work = args.work or tempfile.mkdtemp(prefix="wpm-smoke-")
    os.makedirs(work, exist_ok=True)
    print(f"mode={args.mode} week={week} testing={len(chosen)} "
          f"missing={missing} work={work}")
    results = []
    for name, pkg in chosen:
        r = test_package(args.wpm, args.source_url, work, name, pkg,
                         args.keep_roots)
        results.append(r)
        mark = "ok  " if r["stage"] == "pass" else "FAIL"
        print(f"{mark} {name} {r['version']} stage={r['stage']} "
              f"install={r.get('install_seconds', '-')}s {r['detail']}")
    failed = [r for r in results if r["stage"] != "pass"]
    report = {"index_version": index.get("version"),
              "source_url": args.source_url, "mode": args.mode,
              "week": week, "tested": len(results), "missing": missing,
              "results": results, "failed": failed}
    with open(args.out, "w") as fh:
        json.dump(report, fh, indent=1)
    print(f"tested={len(results)} failed={len(failed)} "
          f"(install={sum(1 for r in failed if r['stage'] == 'install')}, "
          f"link={sum(1 for r in failed if r['stage'] == 'link')}, "
          f"probe={sum(1 for r in failed if r['stage'] == 'probe')})")
    if not args.keep_roots:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
