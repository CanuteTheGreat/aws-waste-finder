# Changelog

All notable changes. Versions are git tags; each tag has a Forgejo release with checksums.

## 1.4.0 - 2026-12-29

- Command-line standard of the Errant Solutions tools (docs/CLI-CONTRACT.md): `--help` is at most 80 columns wide, with `Target`, `Checks`, `Output`, `Failing` and `Network` blocks, 4 examples and one exit-code table.
- New `--fail-on {high,medium,low,never}`. A finding that counts toward the exit code has a severity from its estimated monthly cost: high $50 or more, medium $10 or more (an idle RDS instance is at least medium), low anything else. The default `low` exits 1 for any such finding, exactly as before; `never` always exits 0 for findings. There are no old `--fail-on` values, so there are no aliases.
- `--min-savings USD` is unchanged and combines with `--fail-on`: exit 1 needs both.
- New `--timeout SECONDS` (default 60, botocore's own default): the connect and read timeout of every AWS request.
- Every error is one line, `aws-waste-finder: error: <what> (<what to do>)`; a typo in an option or a value says `did you mean ...?`; options are no longer abbreviated (`--min-sav` is an error). An unexpected error is one such line with exit 3.
- AWS not reachable or configured (no region, no credentials, unknown profile, API error, timeout, every region failed) still exits 2 and now also prints `exit 2 (legacy: unreachable target)`. Legacy codes are removed in the next major version, not before 2027-07-01.
- Running with no arguments prints the help on stderr and exits 2 (it used to scan with the default credentials and region). Any non-empty argument list works as before.
- A missing boto3 no longer stops `--help`; the error is one line (`boto3 is not installed`), exit 2.
- The download file name is `aws-waste-finder.py` (the old `aws_waste_finder.py` name redirects).
- `--json` is unchanged (`version` is 1.4.0).

## 1.3.1 - 2026-12-01

- Internal: the log-group size lookup no longer passes a redundant default (`g.get("storedBytes") or 0`); behaviour is unchanged. It removes the one equivalent mutant the nightly mutation gate kept counting as new.

## 1.3.0 - 2026-11-23

- Shared CLI contract across the Errant Solutions tools ([docs/CLI-CONTRACT.md](docs/CLI-CONTRACT.md)): exit 0 clean, 1 findings, 2 usage/input error, 3 unexpected runtime error (an uncaught exception used to be a traceback with exit 1). Exit codes this tool already documented for other cases are kept and marked legacy in the README.
- New `--quiet` / `-q`: no stdout, exit code only (errors stay on stderr).
- `--json` now carries `schema_version` (1), `tool` and `exit_code` next to the existing keys (nothing removed or renamed).
- The JSON Schema of the `--json` output is in `schema/`; contract tests (exit codes, JSON against the schema, quiet, stderr) run on every push, and the push trigger now covers every branch.

## 1.2.1 - 2026-10-17

- The estimated total no longer counts the same dollars twice: a stopped instance's gp2 volume (already in the stopped instance's cost) and an old snapshot that belongs to an unused AMI (already in the AMI's cost) stay listed, marked `counted_in`, but are left out of the sum.
- An RDS instance is only reported idle when its CloudWatch DatabaseConnections metrics cover the whole `--idle-days` window and are all zero; a database with no metrics yet (e.g. created yesterday) goes to the review list with a note instead of being flagged.
- Tests: accuracy suite (a mixed account where the flagged IDs must match exactly and the total must equal the list-price sum; read-only API/IAM policy check), mutation testing (nightly), claims ledger.

## 1.2.0 - 2026-10-16

- **Multi-region**: `--region` is repeatable and `--all-regions` scans every enabled region in parallel; a failing
  region is reported in `region_errors` without stopping the others.
- **Estimated monthly cost** on every finding and in total (bundled us-east-1 list prices, `--prices` to
  override) and `--min-savings` as a CI/cron gate.
- New checks: gp2 -> gp3 candidates, AMIs no instance uses, Classic ELBs with no InService instances, RDS with no
  connections over `--idle-days` (CloudWatch), unattached network interfaces, empty log groups and log groups
  without retention. Old snapshots note which AMI uses them; stopped instances list their volumes.
- **Breaking:** `--json` output is now `{"version", "regions": {region: findings}, "region_errors",
  "estimated_monthly_usd"}`; RDS instances with zero connections are now flagged (exit 1) instead of only listed.
- Installable as a package: `pipx install git+https://git.canutethegreat.com/CanuteTheGreat/aws-waste-finder.git`
  puts a `aws-waste-finder` command on PATH (pyproject.toml, MIT license metadata).
- `--version` flag.
- Exit codes follow the shared convention: 0 = clean, 1 = findings at/above the gate, 2 = error or bad usage.
- Every tag now publishes a Forgejo release with this changelog, the wheel, the sdist and SHA256SUMS.
- CI installs the package with pip in a clean venv and checks `--version`/`--help` on every push.

## 1.1.0 - 2026-10-16

- Don't let one target-group-less load balancer abort the idle-LB check; show failed checks in the text report
- Fix NAT gateway query that crashed every run, paginate, add CI tests
- Catch NoRegionError/NoCredentialsError/ProfileNotFound with a friendly message instead of a raw traceback

## 1.0.0 - 2026-09-15

- First public release.
