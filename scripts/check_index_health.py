#!/usr/bin/env python3
"""wpm index health check: stream-download every artifact URL in index.json,
verify sha256 + size against the pin, and write a JSON report.

An artifact is healthy if ANY of its URLs verifies (urls are mirrors).
Exit code is always 0; drift is reported in the JSON (the workflow decides
what to do with it) so one bad host never fails the whole sweep.
"""
import argparse, hashlib, json, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

UA = {"User-Agent": "wpm-index-health/1.0 (+https://github.com/unixwin/wpm-source)"}
SELF_HOSTS = ("github.com",)  # placeholder; third-party filter below excludes self-hosted too

def is_third_party(url):
    u = urlparse(url)
    return u.netloc != "github.com" and "wpm-artifacts" not in url and "caomengxuan666" not in url

def check_url(url, expected_sha, expected_size):
    h = hashlib.sha256(); n = 0
    deadline = time.monotonic() + 900  # a trickling host must not hold a shard hostage
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=60) as r:
            while True:
                if time.monotonic() > deadline:
                    return {"url": url, "status": "timeout_900s", "actual_size": n}
                chunk = r.read(1 << 20)
                if not chunk: break
                h.update(chunk); n += len(chunk)
    except urllib.error.HTTPError as e:
        return {"url": url, "status": f"http_{e.code}"}
    except Exception as e:
        return {"url": url, "status": f"error:{type(e).__name__}:{e}"[:120]}
    actual = h.hexdigest()
    if actual != expected_sha:
        return {"url": url, "status": "hash_mismatch", "actual_sha256": actual, "actual_size": n}
    if expected_size is not None and n != expected_size:
        return {"url": url, "status": "size_mismatch", "actual_size": n}
    return {"url": url, "status": "ok", "size": n}

def check_artifact(row):
    results = [check_url(u, row["sha256"], row["size"]) for u in row["urls"]]
    ok = any(r["status"] == "ok" for r in results)
    return {**row, "healthy": ok, "checks": results}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default="index.json")
    ap.add_argument("--out", default="health-report.json")
    ap.add_argument("--only-third-party", action="store_true")
    ap.add_argument("--shard", default="1/1", help="K/N: take every Nth artifact starting at K-1")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    k, n = (int(x) for x in args.shard.split("/"))
    d = json.load(open(args.index))
    rows = []
    for p in d["packages"]:
        for arch, a in (p.get("artifacts") or {}).items():
            if not a.get("urls"): continue
            if args.only_third_party and not any(is_third_party(u) for u in a["urls"]): continue
            rows.append({"name": p["name"], "version": p["version"], "arch": arch,
                         "type": a.get("type"), "sha256": a["sha256"],
                         "size": a.get("size"), "urls": a["urls"]})
    rows = [r for i, r in enumerate(rows) if i % n == k - 1]
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        done = list(ex.map(check_artifact, rows))
    bad = [r for r in done if not r["healthy"]]
    json.dump({"checked": len(done), "unhealthy": bad}, open(args.out, "w"), indent=1)
    print(f"checked={len(done)} unhealthy={len(bad)}")
    for r in bad:
        print("DRIFT:", r["name"], r["arch"], [c["status"] for c in r["checks"]])

if __name__ == "__main__":
    main()
