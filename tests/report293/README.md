# Offline install-smoke regression for #293

Use a full Git clone with the baseline commits, Linux, Bash, Python 3.10+,
PyYAML 6 and Node 20+. From this directory run

    npm ci --ignore-scripts
    CALLS_FILE=/tmp/report293.csv python3 -B replay.py

The test loads the current workflow and two historical snapshots from Git.
Use a trusted checkout. Only the report and summary snippets run. Their PATH
contains Python, cat, date and a mock gh. No GitHub credentials are inherited.
The artifact check covers the upload configuration and unchanged report bytes.
The mock assumes a working repository context even on main to expose what
would happen after restoring GH_REPO. Tests never contact a tracking issue.

## Current behavior

This handoff keeps the draft's triggers, scope selection, PR gate, smoke
summary and install-report artifact. Scheduled and unscoped dispatch runs
also show the scoped x64 failure details and missing count in the report
job summary. Explicit lists and pull requests retain their smoke summary
and artifact. They skip the separate report job as before.

The report job no longer has issue write access or receives a gh token.
Maintainers review the artifact, check affected packages and architectures
against earlier failures, and handle labels, issue creation, updates,
comments and closure manually. There is no automatic issue notification.
Existing tracking issues remain untouched. The separate index-health
workflow is unchanged.

## Second failure

The same command runs red_cases.py with a temporary issue body. The old
f470779 workflow seeds a failure from bucket 1. Bucket 2 then reports a
different failing package. A second scenario seeds an unresolved ARM64
failure for the same package now failing on x64. The ARM64 history is
synthetic because the producer currently tests x64 only.

The candidate in both tests is the actual checked-out workflow. The two
historical patches target f470779 only. The fixture applies append.patch
to a temporary copy of that commit with the standard patch utility for
comparison. The append alternative still writes to the issue and is not
enabled. summary-only.patch records the original proposal, now implemented
with direct step summary output and explicit scope information.
