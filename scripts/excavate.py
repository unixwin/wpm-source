#!/usr/bin/env python3
"""wpm index excavator: Scoop-style automatic index updates.

Each package in index.json may carry an `update` block (see
docs/index-schema.md). For `mode: "auto"` entries this script:

  * asks the upstream where the newest version is (checkver:
    GitHub releases, or a URL returning JSON / plain text),
  * renders the per-arch download URLs from the entry's templates,
  * downloads every artifact, measures sha256 + size from the real
    bytes, and verifies the entry's `files` mappings still exist
    inside the archive,
  * for `mirror: true` entries, publishes the new artifacts to
    unixwin/wpm-artifacts releases first and points the index at
    the mirror (upstream URL kept as fallback),
  * rewrites the package entry in index.json.

Modes:
  --validate   check every auto config still reproduces the pinned
               URLs byte-for-byte when fed the pinned version
               (template self-check). No network except none.
  --check      report which auto packages have a newer upstream
               version; writes a JSON report. Downloads nothing.
  --apply      like --check, but downloads artifacts and rewrites
               index.json in place for the selected packages.
               Branch/commit/PR handling belongs to the caller
               (see .github/workflows/excavator.yml).

Exit code is 0 unless the index or a config is malformed; per-package
failures are reported in the JSON report, never fatal to the run -
same contract as scripts/check_index_health.py.

Auth: uses GH_TOKEN or GITHUB_TOKEN env when present (GitHub API +
gh CLI for mirror uploads). Works unauthenticated for public repos
at the public rate limit.
"""
import argparse, hashlib, io, json, os, re, subprocess, sys, tarfile, time
import urllib.request, urllib.error, zipfile
from urllib.parse import quote, unquote

UA = {"User-Agent": "wpm-excavator/1.0 (+https://github.com/unixwin/wpm-source)"}
API = "https://api.github.com"
MIRROR_REPO = "unixwin/wpm-artifacts"

# ---------------------------------------------------------------- versions

def split_revision(v):
    """'5.4.1-unixwin2' -> ('5.4.1', 'unixwin2'); '1.2.3' -> ('1.2.3', None)."""
    m = re.match(r"^(\d+(?:\.\d+)*)(?:-(.+))?$", v)
    if m:
        return m.group(1), m.group(2)
    return None, None


def _nat_chunks(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s) if t != ""]


def _cmp(a, b):
    return (a > b) - (a < b)


def compare_versions(a, b):
    """Ordering per AGENTS.md: dotted-numeric core, then an optional
    Debian-style packaging revision (5.4.1-unixwin2 > 5.4.1-unixwin1
    > 5.4.1). Vendor spellings fall back to a natural chunk compare.
    Returns -1/0/1, or None when the pair is not confidently orderable.
    """
    if a == b:
        return 0
    ca, ra = split_revision(a)
    cb, rb = split_revision(b)
    if ca is not None and cb is not None:
        ta = [int(x) for x in ca.split(".")]
        tb = [int(x) for x in cb.split(".")]
        n = max(len(ta), len(tb))
        ta += [0] * (n - len(ta))
        tb += [0] * (n - len(tb))
        if ta != tb:
            return _cmp(ta, tb)
        if ra is None and rb is None:
            return 0
        if ra is None:
            return -1
        if rb is None:
            return 1
        return _cmp(_nat_chunks(ra), _nat_chunks(rb))
    # Conservative fallback for vendor spellings (9.5.0.0p1, r42, dates).
    ka, kb = _nat_chunks(a), _nat_chunks(b)
    if len(ka) == len(kb) and all(type(x) is type(y) for x, y in zip(ka, kb)):
        return _cmp(ka, kb)
    return None


# ---------------------------------------------------------------- templates

PLACEHOLDER = re.compile(r"\$(version(?:_nodot|_us|_dash|_mm|_major|_core)?|tagq?|match[A-Z][A-Za-z0-9]*)")


def version_forms(version):
    parts = version.split(".")
    core = re.search(r"\d+(?:\.\d+)+", version)
    return {
        "version": version,
        "version_core": core.group(0) if core else version,
        "version_nodot": version.replace(".", ""),
        "version_us": version.replace(".", "_"),
        "version_dash": version.replace(".", "-"),
        "version_mm": ".".join(parts[:2]),
        "version_major": parts[0],
    }


def render(template, values):
    """Substitute $placeholders from `values` (dict)."""
    def sub(m):
        key = m.group(1)
        if key == "tag":
            return values["tag"]
        if key == "tagq":
            return quote(values["tag"], safe="/")
        if key.startswith("match"):
            return values["match"][key[5:]]
        return values[key]
    return PLACEHOLDER.sub(sub, template)


def template_regex(template):
    """Turn a tag template into a regex: literal parts escaped,
    $version -> named group 'version', $match<Name> -> named group."""
    out, pos = [], 0
    for m in PLACEHOLDER.finditer(template):
        out.append(re.escape(template[pos:m.start()]))
        key = m.group(1)
        if key == "version":
            out.append(r"(?P<version>.+?)")
        elif key.startswith("match"):
            out.append(r"(?P<%s>.+?)" % key[5:].lower())
        else:
            raise ValueError(f"placeholder ${key} not allowed in tag template")
        pos = m.end()
    out.append(re.escape(template[pos:]))
    return re.compile("^" + "".join(out) + "$")


def parse_tag(cfg, tag):
    """Extract {version, match{...}} from an upstream tag using the
    entry's tag_template / tag_regex / version_template. None on miss."""
    groups = {}
    if cfg.get("tag_regex"):
        m = re.match(cfg["tag_regex"], tag)
        if not m:
            return None
        groups = {k: v for k, v in m.groupdict().items() if v is not None}
    elif cfg.get("tag_template"):
        m = template_regex(cfg["tag_template"]).match(tag)
        if not m:
            return None
        groups = {k: v for k, v in m.groupdict().items() if v is not None}
    else:
        v = tag[1:] if tag.startswith("v") else tag
        if not re.fullmatch(r"[\d.]+", v):
            return None
        groups = {"version": v}
    vt = cfg.get("version_template", "$version")
    version = vt
    for name, val in groups.items():
        version = version.replace("$match" + name.capitalize(), val)
    version = version.replace("$version", groups.get("version", ""))
    match = {k.capitalize(): v for k, v in groups.items() if k != "version"}
    return {"version": version, "match": match}


# ---------------------------------------------------------------- http

def http_get(url, timeout=60, headers=None):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), r.headers.get_content_type()
        except Exception as e:  # IncompleteRead, URLError, resets: retry
            last = e
            time.sleep(1 + 2 * attempt)
    raise last


def gh_headers():
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    h = {"Accept": "application/vnd.github+json"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    return h


def gh_json(path):
    body, _ = http_get(API + path, headers=gh_headers())
    return json.loads(body)


def download_measure(url, timeout=1200):
    """Stream-download; return (sha256, size, bytes) - bytes only kept
    in memory because callers need them for archive listing / mirror
    upload; wpm artifacts are at most a few hundred MB."""
    h = hashlib.sha256()
    buf = io.BytesIO()
    deadline = time.monotonic() + timeout
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"download exceeded {timeout}s: {url}")
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            buf.write(chunk)
    return h.hexdigest(), buf.tell(), buf.getvalue()


# ---------------------------------------------------------------- checkver

def checkver_github(cfg):
    """Newest release whose tag (or asset names) parses under the
    entry's pattern. Fast path: /releases/latest. Monorepos publish
    several components from one repo (kustomize also tags kyaml/*,
    api/*, ...), so when the latest release belongs to another
    component, scan the recent-releases list for the first one that
    parses - foreign tags never parse under our template."""
    def attempt(rel):
        tag = rel["tag_name"]
        if cfg.get("version_from") == "asset":
            rx = re.compile(cfg["asset_regex"])
            for asset in rel.get("assets", []):
                m = rx.search(unquote(asset["name"]))
                if m:
                    groups = {k: v for k, v in m.groupdict().items() if v}
                    return {"version": groups.pop("version"), "tag": tag,
                            "match": {k.capitalize(): v for k, v in groups.items()}}
            return None
        parsed = parse_tag(cfg, tag)
        if parsed is None:
            return None
        parsed["tag"] = tag
        return parsed

    try:
        got = attempt(gh_json(f"/repos/{cfg['repo']}/releases/latest"))
        if got:
            return got
    except Exception:
        pass
    rels = gh_json(f"/repos/{cfg['repo']}/releases?per_page=30")
    for rel in rels:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        got = attempt(rel)
        if got:
            return got
    raise LookupError(f"no release of {cfg['repo']} matches the configured pattern")


def checkver(cfg):
    """Return {version, tag, match} for the newest upstream release."""
    source = cfg.get("source")
    if source == "github":
        return checkver_github(cfg)
    if source == "url":
        body, ctype = http_get(cfg["check_url"])
        text = body.decode("utf-8", "replace")
        rx = cfg.get("version_regex")
        reject = cfg.get("version_reject")

        def extract(raw):
            if rx:
                m = re.search(rx, raw)
                if not m:
                    return None
                gd = {k: v for k, v in m.groupdict().items() if v is not None}
                return gd.get("version", m.group(1) if m.groups() else m.group(0))
            return raw.strip()

        if cfg.get("jsonpath_list") is not None:
            data = json.loads(text)
            items = data if cfg["jsonpath_list"] == "$" else jsonpath_get(data, cfg["jsonpath_list"])
            field = cfg.get("version_field", "version")
            for item in items:
                raw = str(item.get(field, "")) if isinstance(item, dict) else str(item)
                version = extract(raw)
                if version is None:
                    continue
                if reject and re.search(reject, version):
                    continue  # e.g. nodejs.org lists next-major alphas first
                return {"version": version, "tag": version, "match": {}}
            raise LookupError(f"no acceptable version in {cfg['check_url']} list")
        if cfg.get("jsonpath"):
            text = str(jsonpath_get(json.loads(text), cfg["jsonpath"]))
        if rx:
            m = re.search(rx, text)
            if not m:
                raise LookupError(f"version_regex did not match {cfg['check_url']} response")
            gd = {k: v for k, v in m.groupdict().items() if v is not None}
            if "version" in gd:
                version = gd.pop("version")
                return {"version": version, "tag": version,
                        "match": {k.capitalize(): v for k, v in gd.items()}}
            return {"version": m.group(1), "tag": m.group(1), "match": {}}
        version = text.strip()
        if reject and re.search(reject, version):
            raise LookupError(f"latest version {version!r} rejected by version_reject")
        return {"version": version, "tag": version, "match": {}}
    raise ValueError(f"unknown update source: {source!r}")


def jsonpath_get(data, path):
    """Tiny subset: $.a.b, $.a[0].b, $[0].version."""
    cur = data
    for tok in re.findall(r"\.([A-Za-z0-9_]+)|\[(\d+)\]", path):
        key, idx = tok
        cur = cur[key] if key else cur[int(idx)]
    return cur


# ---------------------------------------------------------------- archives

def archive_names(kind, data):
    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return z.namelist()
    if kind in ("tar.gz", "tgz", "tar.xz"):
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            return t.getnames()
    return None  # exe and friends: nothing to list


def files_present(kind, data, files):
    """Every files[].from must exist in the archive (bare names may sit
    under one top-level directory, e.g. ripgrep-<ver>-<triple>/rg.exe)."""
    names = archive_names(kind, data)
    if names is None:
        return None
    missing = []
    for f in files:
        frm = f["from"]
        if frm.endswith("/"):
            ok = any(n == frm.rstrip("/") or n.startswith(frm) or ("/" + frm) in n
                     for n in names)
        else:
            ok = any(n == frm or n.endswith("/" + frm) for n in names)
        if not ok:
            missing.append(frm)
    return missing


# ---------------------------------------------------------------- mirror

def mirror_asset_name(name, version, arch, upstream_filename):
    """wpm-artifacts naming convention (see existing releases):
    <name>-<version>-win-<arch><ext>, e.g.
    kubectl-1.36.3-win-windows-x64.exe."""
    suffix = ""
    for ext in (".tar.gz", ".tar.xz", ".tgz", ".zip", ".exe"):
        if upstream_filename.endswith(ext):
            suffix = ext
            break
    if not suffix:
        suffix = os.path.splitext(upstream_filename)[1]
    return f"{name}-{version}-win-{arch}{suffix}"


def mirror_publish(name, version, staged):
    """Publish all arches of a mirrored package to the wpm-artifacts
    release <name>-<version> (created when absent), with the
    sha256.txt / size.txt sidecars the existing releases carry.
    `staged`: {arch: {filename, data, sha256, size}}.
    Returns {arch: mirror_url}."""
    import tempfile
    tag = f"{name}-{version}"
    tmpdir = tempfile.mkdtemp(prefix="wpm-mirror-")
    paths, sha_lines, size_lines, urls = [], [], [], {}
    try:
        for arch in sorted(staged):
            s = staged[arch]
            aname = mirror_asset_name(name, version, arch, s["filename"])
            path = os.path.join(tmpdir, aname)
            with open(path, "wb") as fh:
                fh.write(s["data"])
            paths.append(path)
            sha_lines.append(f"{s['sha256']}  {aname}")
            size_lines.append(f"{s['size']} {aname}")
            urls[arch] = (f"https://github.com/{MIRROR_REPO}/releases/"
                          f"download/{tag}/{aname}")
        for fname, lines in (("sha256.txt", sha_lines), ("size.txt", size_lines)):
            path = os.path.join(tmpdir, fname)
            with open(path, "w") as fh:
                fh.write("\n".join(lines) + "\n")
            paths.append(path)
        r = subprocess.run(["gh", "release", "view", tag, "--repo", MIRROR_REPO,
                            "--json", "tagName"], capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run(["gh", "release", "create", tag, "--repo", MIRROR_REPO,
                            "--title", f"{name} {version}",
                            "--notes", "Mirrored by wpm-excavator for the wpm index."],
                           capture_output=True, text=True, check=True)
        subprocess.run(["gh", "release", "upload", tag, *paths,
                        "--repo", MIRROR_REPO, "--clobber"],
                       capture_output=True, text=True, check=True)
    finally:
        for p in paths:
            if os.path.exists(p):
                os.unlink(p)
        os.rmdir(tmpdir)
    return urls


# ---------------------------------------------------------------- core

def current_values(pkg):
    """Placeholder values for the pinned version, for --validate."""
    cfg = pkg["update"]
    vals = version_forms(pkg["version"])
    vals["match"] = {}
    vals["tag"] = None
    if cfg.get("source") == "github" and cfg.get("tag_template"):
        vals["tag"] = render(cfg["tag_template"], {**vals, "tag": ""})
    elif cfg.get("source") == "github" and cfg.get("tag_regex"):
        vals["tag"] = "(regex)"  # cannot render; validate parses instead
    return vals


def validate_entry(pkg):
    """Self-check: templates fed with the pinned version must
    reproduce the pinned artifact URLs byte-for-byte, and the pinned
    tag must parse back to the pinned version. Catches template
    mistakes AND arch skew in the entry itself (one arch pinned to a
    different upstream release than the declared version)."""
    cfg = pkg["update"]
    problems = []
    templates = cfg.get("url_templates") or {}
    for arch, art in (pkg.get("artifacts") or {}).items():
        tpl = templates.get(arch)
        if tpl is None:
            problems.append(f"no url_template for {arch}")
            continue
        vals = version_forms(pkg["version"])
        vals["match"] = {}
        vals["tag"] = pkg["version"]
        if cfg.get("source") == "github":
            m = re.search(r"/releases/download/(.+)/[^/]+$", art["urls"][0])
            if m:
                vals["tag"] = unquote(m.group(1))
                if cfg.get("version_from") != "asset" and (
                        cfg.get("tag_template") or cfg.get("tag_regex")):
                    parsed = parse_tag(cfg, vals["tag"])
                    if not parsed or parsed["version"] != pkg["version"]:
                        problems.append(
                            f"{arch}: pinned tag {vals['tag']!r} does not parse "
                            f"to pinned version {pkg['version']!r}")
                    else:
                        vals["match"] = parsed["match"]
        got = render(tpl, vals)
        if got != art["urls"][0]:
            problems.append(f"{arch}: template renders {got} != pinned {art['urls'][0]}")
    return problems


def plan_update(pkg):
    """None when already current, else a plan dict (no downloads)."""
    cfg = pkg["update"]
    found = checkver(cfg)
    cur = pkg["version"]
    order = compare_versions(found["version"], cur)
    extra = ""
    if order is None:
        order = 1
        extra = " (version spellings not orderable; upstream latest treated as newer)"
    if order <= 0:
        # Tie-break on extra tag groups (bsdtar v3.8.1-3 -> v3.8.1-4):
        cur_tag_vals = None
        if cfg.get("source") == "github" and (cfg.get("tag_template") or cfg.get("tag_regex")):
            cur_url = next(iter((pkg.get("artifacts") or {}).values()))["urls"][0]
            m = re.search(r"/releases/download/(.+)/[^/]+$", cur_url)
            if m:
                cur_tag_vals = parse_tag(cfg, unquote(m.group(1)))
        if cur_tag_vals and found["match"] and cur_tag_vals["match"]:
            for key in found["match"]:
                a, b = found["match"].get(key, ""), cur_tag_vals["match"].get(key, "")
                c = _cmp(_nat_chunks(a), _nat_chunks(b)) if a and b else 0
                if c > 0:
                    order = 1
                    extra = f" (same version, tag group {key}: {b} -> {a})"
                    break
                if c < 0:
                    break
    if order <= 0:
        return None
    vals = {**version_forms(found["version"]), "tag": found["tag"],
            "match": found["match"]}
    urls = {}
    for arch, tpl in (cfg.get("url_templates") or {}).items():
        urls[arch] = render(tpl, vals)
    return {"name": pkg["name"], "old": cur, "new": found["version"],
            "tag": found["tag"], "urls": urls, "note": extra.strip(),
            "mirror": bool(cfg.get("mirror")),
            "release_url": (f"https://github.com/{cfg['repo']}/releases/tag/{found['tag']}"
                            if cfg.get("source") == "github" else cfg.get("check_url"))}


def apply_update(pkg, plan):
    """Download artifacts, measure them, rewrite the entry in place.
    Returns a detail dict for the PR body."""
    cfg = pkg["update"]
    if cfg.get("mirror") and os.environ.get("WPM_EXCAVATOR_NO_MIRROR"):
        raise LookupError("mirror package skipped: this run's token cannot "
                          "write unixwin/wpm-artifacts (fallback token mode)")
    detail = {"name": pkg["name"], "old": plan["old"], "new": plan["new"],
              "tag": plan["tag"], "release_url": plan["release_url"],
              "note": plan["note"], "arches": {}, "files_missing": {},
              "hash_mode": cfg.get("hash", "download"), "mirror": bool(cfg.get("mirror"))}
    new_artifacts = {}
    staged = {}
    for arch, art in (pkg.get("artifacts") or {}).items():
        url = plan["urls"][arch]
        if detail["hash_mode"] == "sums":
            sha, size, data = measure_via_sums(cfg, arch, url, plan)
        else:
            sha, size, data = download_measure(url)
        missing = files_present(art.get("type"), data, art.get("files", []))
        if missing:
            detail["files_missing"][arch] = missing
        staged[arch] = {"art": art, "url": url, "sha256": sha, "size": size,
                        "data": data, "filename": unquote(url.rsplit("/", 1)[-1])}
        detail["arches"][arch] = {"url": url, "sha256": sha, "size": size}
    mirror_urls = {}
    if cfg.get("mirror"):
        mirror_urls = mirror_publish(pkg["name"], plan["new"], staged)
    for arch, s in staged.items():
        urls = [mirror_urls[arch], s["url"]] if arch in mirror_urls else [s["url"]]
        new_art = dict(s["art"])
        new_art.update({"sha256": s["sha256"], "size": s["size"], "urls": urls})
        new_artifacts[arch] = new_art
    pkg["version"] = plan["new"]
    pkg["artifacts"] = new_artifacts
    return detail


def measure_via_sums(cfg, arch, url, plan):
    """hash mode 'sums': take sha256 from the upstream checksum file;
    still downloads the artifact to measure size and verify bytes."""
    vals = {**version_forms(plan["new"]), "tag": plan["tag"], "match": {}}
    sums_url = render(cfg["hash_url_template"], vals)
    body, _ = http_get(sums_url)
    text = body.decode("utf-8", "replace")
    filename = unquote(url.rsplit("/", 1)[-1])
    sha = None
    for line in text.splitlines():
        if filename in line:
            m = re.search(r"\b([0-9a-f]{64})\b", line)
            if m:
                sha = m.group(1)
                break
    if sha is None and cfg.get("hash_regex"):
        m = re.search(cfg["hash_regex"], text)
        if m:
            sha = m.group("sha256")
    if sha is None:
        raise LookupError(f"no hash for {filename} in {sums_url}")
    got, size, data = download_measure(url)
    if got != sha:
        raise ValueError(f"sums-file hash {sha} != measured {got} for {url}")
    return sha, size, data


def dump_index(index):
    return json.dumps(index, indent=2, ensure_ascii=False) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default="index.json")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--validate", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated package names")
    ap.add_argument("--out", default="", help="JSON report path")
    args = ap.parse_args()

    index = json.load(open(args.index))
    only = {n.strip() for n in args.only.split(",") if n.strip()}
    pkgs = [p for p in index["packages"]
            if (p.get("update") or {}).get("mode") == "auto"
            and (not only or p["name"] in only)]
    report = {"mode": "validate" if args.validate else "check" if args.check else "apply",
              "considered": [p["name"] for p in pkgs], "updates": [], "errors": []}

    if args.validate:
        bad = 0
        for p in pkgs:
            problems = validate_entry(p)
            if problems:
                bad += 1
                report["errors"].append({"name": p["name"], "problems": problems})
        print(f"validate: {len(pkgs)} auto entries, {bad} failing self-check")
        for e in report["errors"]:
            print(" FAIL", e["name"], e["problems"])
        if args.out:
            json.dump(report, open(args.out, "w"), indent=1)
        return 1 if bad else 0

    for p in pkgs:
        try:
            plan = plan_update(p)
            if plan is None:
                continue
            if args.check:
                report["updates"].append(plan)
                print(f"UPDATE {p['name']}: {plan['old']} -> {plan['new']}")
            else:
                detail = apply_update(p, plan)
                report["updates"].append(detail)
                flag = " FILES-MISSING:" + str(detail["files_missing"]) if detail["files_missing"] else ""
                print(f"APPLIED {p['name']}: {plan['old']} -> {plan['new']}{flag}")
        except Exception as e:  # one bad upstream must not sink the run
            report["errors"].append({"name": p["name"], "error": f"{type(e).__name__}: {e}"[:300]})
            print(f"ERROR {p['name']}: {type(e).__name__}: {e}", file=sys.stderr)

    if args.apply and report["updates"]:
        with open(args.index, "w") as fh:
            fh.write(dump_index(index))
    if args.out:
        json.dump(report, open(args.out, "w"), indent=1)
    print(f"done: {len(report['updates'])} update(s), {len(report['errors'])} error(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
