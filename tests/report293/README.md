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
