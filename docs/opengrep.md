# Opengrep security scans

The same read-only static scan runs locally and on GitHub. The script downloads
a checksum-verified Opengrep version and a pinned rules revision. It scans
tracked application source without running or building it. No account, token or
running Flocki instance is needed. It requires Git, curl, Python 3 and Bash on
macOS or Linux (including WSL).

## Run locally

On a clean checkout of `main`, scan the full application:

```sh
bash tools/opengrep-scan.sh
```

On a clean checkout of a PR branch, report findings introduced since the branch
diverged from `main`:

```sh
git fetch origin main
bash tools/opengrep-scan.sh "$(git merge-base HEAD origin/main)"
```

The command prints a finding count and writes `opengrep-results.sarif` (ignored
by Git). Use a SARIF viewer to inspect it, or set `OPENGREP_REPORT` to choose a
different output path. A finding is a lead to review, not proof of a bug; zero
findings are not proof that a repository is secure. This is a source scan, not
dependency, runtime, or full cross-file analysis.

## Run on GitHub

On the repository’s **Actions** tab, open **Opengrep security scan → Run
workflow** and run it on `main`. Leave **PR number** blank for a full scan or
enter a PR number for a diff against its merge base. The PR must have a
merge ref available. Results upload to **Security → Code scanning**; PR
findings can appear in the PR review. Code scanning must be available/enabled
for the repository.

The workflow is manual only. Findings do not make the scanner fail, and this
change adds no required checks or branch protection. Scanner errors and failed
uploads still fail the run. For PR scans, GitHub uses the scan wrapper and rules
from the trusted workflow, not commands from the PR.
