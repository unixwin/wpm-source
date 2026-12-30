# Read-only rehearsal for an official schema 1 candidate

From the repository root, run the fixtures and compare two local files (Python 3.9+).

```sh
python3 -m doctest -v docs/index-shadow.md
WPM_BASE=index.json WPM_CANDIDATE=/tmp/candidate.json python3 -m doctest docs/index-shadow.md

```

Both paths default to index.json. Supply an independently accepted base from
the same source. A failed comparison exits nonzero and prints the decision
and all affected IDs. Nothing is downloaded, installed, written or promoted.

## Contract

At WinuxCmd b8e19c4, .github/scripts/update-wpm-source-index.ps1 updates
winuxcmd and the official date fields. The release job opens a source PR
and attempts to merge it. Other updates can share the same index date.
Neither that date nor a package version string uniquely identifies a snapshot.

In src/commands/wpm.cpp, try_fetch_index tries built-in and configured
sources until parsed JSON contains packages. update_index persists it and
records provenance. load_index tries the local file then the builtin.
Keep the original schema and all metadata intact for those clients.
Never add mirror URLs from a candidate to the trusted source list.

This rehearsal checks selected structural invariants and ID/architecture
continuity. It assumes intentional removals get separate review. It does
not establish freshness, verify assets, compare package versions or replace
validate-index.ps1, excavator self-checks, index-health or install smoke.

## Executable examples

Reject unreadable snapshots, ambiguous JSON and empty package lists.

```pycon
>>> import json, os, re
>>> from pathlib import Path
>>> def unique(pairs):
...     obj = dict(pairs)
...     if len(obj) != len(pairs):
...         raise ValueError("duplicate field")
...     return obj
...
>>> def invalid_number(token):
...     raise ValueError(token)
...
>>> def read(path):
...     try:
...         return json.loads(Path(path).read_text(encoding="utf-8-sig"),
...                           object_pairs_hook=unique, parse_constant=invalid_number)
...     except (OSError, ValueError, RecursionError):
...         return None
...
>>> def text(s):
...     return isinstance(s, str) and bool(s.strip())
...
>>> def items(xs):
...     return isinstance(xs, list) and bool(xs)
...
>>> def artifact(a):
...     return (isinstance(a, dict)
...             and a.get("type") in ("exe", "zip", "tar.gz", "tgz", "tar.xz")
...             and a.get("layout", "flat") in ("flat", "shim")
...             and type(a.get("size")) is int and a["size"] > 0
...             and text(a.get("sha256")) and re.fullmatch("[0-9a-f]{64}", a["sha256"])
...             and items(a.get("urls"))
...             and all(text(u) and re.fullmatch(r"https://[^/\s]+/\S+", u) for u in a["urls"])
...             and items(a.get("files"))
...             and all(isinstance(f, dict) and text(f.get("from")) and text(f.get("to"))
...                     for f in a["files"]))
...

```

Quarantine a whole ID on a malformed architecture or duplicate. Preserve
existing placeholders but flag new artifact-free external entries for review.
Propagate quarantine to aliases and bundles, including unresolved cycles.

```pycon
>>> def inspect(doc, base=None):
...     if not (isinstance(doc, dict) and type(doc.get("schema")) is int
...             and doc["schema"] == 1 and doc.get("name") == "official"
...             and text(doc.get("version")) and text(doc.get("updated"))
...             and items(doc.get("packages"))):
...         return {}, ["<index>"]
...     rows, bad, links = {}, set(), {}
...     for pos, p in enumerate(doc["packages"]):
...         if not isinstance(p, dict) or not text(p.get("name")):
...             bad.add(f"packages[{pos}]")
...             continue
...         name = p["name"]
...         key = name.lower()
...         if key in rows or name != key or name != name.strip():
...             bad.add(key)
...         rows[key] = p
...         commands = p.get("commands", [])
...         if not (text(p.get("version")) and isinstance(commands, list)
...                 and all(map(text, commands))):
...             bad.add(key)
...         arts = p.get("artifacts", {})
...         if not isinstance(arts, dict):
...             bad.add(key)
...             continue
...         for arch, a in arts.items():
...             if arch not in ("windows-x64", "windows-arm64") or not artifact(a):
...                 bad.add(key)
...         if "alias_of" in p or p.get("kind") == "bundle":
...             refs = [p["alias_of"]] if "alias_of" in p else p.get("installs")
...             if arts or not items(refs) or not all(map(text, refs)):
...                 bad.add(key)
...             else:
...                 links[key] = set(refs)
...         elif not arts and base is not None and p != base.get(key):
...             bad.add(key)
...     if base is not None:
...         for key, old in base.items():
...             if key not in rows or (key not in bad and
...                     not old.get("artifacts", {}).keys() <= rows[key].get("artifacts", {}).keys()):
...                 bad.add(key)
...     ready = {k for k in rows.keys() - bad - links.keys() if rows[k].get("artifacts")}
...     while True:
...         more = {k for k, refs in links.items() if k not in bad and refs <= ready} - ready
...         if not more:
...             break
...         ready.update(more)
...     return rows, sorted(bad | (links.keys() - ready))
...
>>> def decide(previous, candidate):
...     base, errors = inspect(previous)
...     if errors:
...         return "stop", errors
...     _, errors = inspect(candidate, base)
...     return ("retain" if errors else "candidate"), errors
...

```

A failed rehearsal retains the complete previous snapshot. Never publish
a filtered list or mix revisions. A future client could try the next configured
mirror first, then use a revalidated last-good snapshot scoped to the same
source and root. Stage a complete replacement alongside the cache and
atomically switch only after validation, keeping the previous generation.
If neither snapshot is usable, report failure and leave installed state alone.

```pycon
>>> from copy import deepcopy
>>> a = dict(type="zip", size=42, sha256="a"*64, urls=["https://example.org/tool.zip"],
...          files=[{"from":"tool.exe", "to":"tool.exe"}])
>>> tool = dict(name="tool", version="r42", artifacts={"windows-x64": a})
>>> alias = dict(name="other", version="1", alias_of="tool")
>>> group = dict(name="kit", version="1", kind="bundle", installs=["other"])
>>> stub = dict(name="later", version="1", kind="external")
>>> good = dict(schema=1, name="official", version="official-2026.01.01",
...             updated="2026-01-01", packages=[tool, alias, group, stub])
>>> decide(good, deepcopy(good))
('candidate', [])
>>> broken = deepcopy(good)
>>> broken["packages"][0]["artifacts"]["windows-x64"]["size"] = True
>>> decide(good, broken)
('retain', ['kit', 'other', 'tool'])
>>> decide(good, dict(good, packages=[alias, group, stub]))
('retain', ['kit', 'other', 'tool'])
>>> decide(good, dict(good, packages=good["packages"] + [dict(tool, name="Tool")]))
('retain', ['kit', 'other', 'tool'])
>>> decide(good, dict(good, packages=[tool, dict(alias, alias_of="kit"), group, stub]))
('retain', ['kit', 'other'])
>>> decide(good, dict(good, packages=[]))
('retain', ['<index>'])
>>> decide(good, dict(good, packages=[tool, dict(alias, alias_of="later"), group, stub]))
('retain', ['kit', 'other'])
>>> arm = dict(tool, artifacts={"windows-arm64": a})
>>> decide(good, dict(good, packages=[arm, alias, group, stub]))
('retain', ['kit', 'other', 'tool'])
>>> decide(None, broken)
('stop', ['<index>'])
>>> decide(read(os.getenv("WPM_BASE", "index.json")), read(os.getenv("WPM_CANDIDATE", "index.json")))
('candidate', [])

```
