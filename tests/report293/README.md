# Offline install-smoke regression for #293

Use a full Git clone with both baseline commits, Linux, Bash, Python 3.10+,
PyYAML 6 and Node 20+. From this directory run

    npm ci --ignore-scripts
    CALLS_FILE=/tmp/report293.csv python3 -B replay.py

The test loads the current workflow and two historical snapshots from Git.
Use a trusted checkout. Only the report and summary snippets run. Their PATH
contains Python, cat, date and a mock gh. No GitHub credentials are inherited.
The artifact check covers the upload configuration and unchanged report bytes.
The mock assumes a working repository context even on main to expose what
would happen after restoring GH_REPO. Tests never contact a tracking issue.

The commit f470779 removes automatic closure. Red reports can still replace
the body of an existing issue. This evidence branch is separate from the draft.

## Second failure

The same command also exercises red_cases.py using a temporary issue body.
The mock first creates an issue for a package from bucket 1. It then sees a
different failing package from bucket 2. A separate scenario seeds unresolved
ARM64 evidence for the same package now failing on x64. This architecture
history is synthetic because the producer currently runs on x64 only.

Both patches are inert alternatives against f470779. Neither is applied to
the workflow in this branch. The fixture applies each to a temporary copy.
The tests additionally require the standard patch utility.

- summary-only.patch keeps summary and artifact delivery and removes the
  issue token. This is the conservative choice when coverage cannot be
  reconciled. It also stops opening new issues for partial failures.
- append.patch posts the new report as a comment instead of replacing the
  body. This preserves the original body but leaves an outdated headline,
  can duplicate comments, and still needs issue write access. The selection
  of the first labeled issue is not a unique incident identifier. An append
  is evidence, not a reconciliation of current state.

Neither alternative automatically closes issues. The branch itself still
contains the earlier green-report fix, so red reports still overwrite the
body unless a separate alternative is adopted.
