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

## API security triage

The initial API scan produced eight findings:

| Findings | Disposition |
| --- | --- |
| CSV export (1) | Editable song names and CCLI identifiers are exported as text when they begin with spreadsheet formula markers or leading control characters. Standard CSV quoting still preserves cell boundaries. Ordinary values, dates and counts are unchanged. The writer suppression is limited to this guarded export. |
| Database password default (1) | Removed the built-in password and checked-in Compose development password. Remote component-based configuration now requires an explicitly supplied password or connection URL. Existing configured connection URLs are unaffected. |
| Scripture parser (1) | Replaced the flagged compound pattern with token-by-token parsing and a bound on normalized references. The parser preserves chapter-only references, numbered books and verse ranges. |
| SQLAlchemy migration DDL (5) | Not request-driven SQL. The identifiers come from fixed, validated migration mappings, fixed role names, or application-owned SQLAlchemy metadata. Identifiers are quoted by the database dialect; the catalog lookup remains parameterized, and public access to compatibility views remains revoked. Narrow rule suppressions record these reviewed exceptions; the rule is still enabled elsewhere. |

CSV is still a text interchange format. If someone edits and re-exports it from
a spreadsheet, that application can change text markers; don't rely on the
original export's protection surviving a round trip.

GitHub receives a separate SARIF copy that omits only accepted in-source
suppressions. The original local report still records them. Run a new full
scan on `main` after merging to reconcile alerts from earlier uploads; a PR
diff does not update main. CodeQL alerts are tracked separately.

The CodeQL warning at `browserSessionService.py:22` is tracked separately:
SHA-256 is used for cryptographically random refresh tokens and for detecting
changes to an already-bcrypt-hashed credential. It is not the password
storage algorithm. No CodeQL suppression or session-format change was added.
