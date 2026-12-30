#!/usr/bin/env python3
"""
AWS Waste Finder — a single-file, dependency-free-except-boto3 script that
finds the most common silent AWS cost drains, in one region, several, or
every enabled region, with an estimated monthly cost for each finding:

  - Unattached EBS volumes (billed with nothing attached)
  - gp2 volumes that would be ~20% cheaper as gp3
  - Unassociated Elastic IPs (billed hourly once unattached)
  - Stopped EC2 instances (still billed for attached EBS storage)
  - Old EBS snapshots (default: >90 days, often forgotten)
  - AMIs you own that no instance uses (their snapshots keep billing)
  - NAT Gateways (a classic silent ~$33/mo-each cost driver)
  - Idle load balancers: ALB/NLB/GWLB with no healthy targets and Classic ELBs
    with no InService instances
  - RDS instances with no connections over --idle-days (CloudWatch), the rest
    listed for manual review
  - Unattached network interfaces, empty CloudWatch log groups and log groups
    that keep data forever (hygiene / informational)

Nothing is deleted or modified — this is read-only, report-only. By design
it never calls a mutating API.

Cost estimates use bundled us-east-1 on-demand list prices (see PRICES; other
regions differ by up to ~30%, and snapshot sizes are an upper bound because
snapshots are incremental). Override them with --prices FILE (JSON, same keys).

By Errant Solutions (errant.solutions).

Requires: boto3, AWS credentials configured normally (profile, env vars, or
instance role). Needs read-only IAM permissions: ec2:Describe*,
elasticloadbalancing:Describe*, rds:Describe*, cloudwatch:GetMetricStatistics,
logs:DescribeLogGroups.

Exit codes (shared CLI contract, docs/CLI-CONTRACT.md): 0 = nothing at or above the --fail-on
level (or total estimated savings below --min-savings), 1 = waste found, 2 = usage error, or
(legacy, kept) no region/credentials/AWS unreachable or every requested region failed, 3 =
unexpected runtime error. --json prints one object with schema_version, tool, version and
exit_code; --quiet prints nothing on stdout.

License: MIT (see LICENSE)
"""
__version__ = "1.4.0"

import argparse
import concurrent.futures
import datetime
import json
import sys

try:
    import boto3
    import botocore.config
except ImportError:  # --help and build_parser() still work; main() says what to install
    boto3 = None

PROG = "aws-waste-finder"
DEFAULT_TIMEOUT = 60.0  # botocore's own default connect/read timeout, now settable with --timeout
HOURS = 730  # AWS bills a month as 730 hours
# us-east-1 on-demand list prices, USD (checked against aws.amazon.com/ebs|vpc|elasticloadbalancing/pricing)
PRICES = {
    "ebs_gb_month": {"gp2": 0.10, "gp3": 0.08, "io1": 0.125, "io2": 0.125, "st1": 0.045, "sc1": 0.015,
                     "standard": 0.05},
    "snapshot_gb_month": 0.05,
    "public_ipv4_hour": 0.005,
    "nat_gateway_hour": 0.045,
    "lb_hour": {"application": 0.0225, "network": 0.0225, "gateway": 0.0125, "classic": 0.025},
    "cloudwatch_logs_gb_month": 0.03,
}
CATEGORIES = [
    # key, title, counts toward the exit code
    ("unattached_volumes", "Unattached EBS volumes", True),
    ("gp2_volumes", "gp2 volumes (gp3 is ~20% cheaper for the same size)", True),
    ("unassociated_eips", "Unassociated Elastic IPs", True),
    ("stopped_instances", "Stopped EC2 instances (still billed for EBS)", True),
    ("old_snapshots", "Old EBS snapshots", True),
    ("unused_amis", "AMIs no instance uses (their snapshots keep billing)", True),
    ("nat_gateways", "NAT Gateways (~$33/mo each + data)", True),
    ("idle_load_balancers", "Idle Load Balancers (no healthy targets / InService instances)", True),
    ("idle_rds_instances", "RDS instances with no connections", True),
    ("rds_instances_for_review", "Other RDS instances (review manually)", False),
    ("unattached_network_interfaces", "Unattached network interfaces", False),
    ("empty_log_groups", "Empty CloudWatch log groups", False),
    ("log_groups_without_retention", "Log groups keeping data forever (no retention)", False),
]


def money(x):
    return None if x is None else round(x, 2)


def pages(client, op, key, **kw):
    """Every item across all result pages (a single Describe call stops at
    the first page -- e.g. 1000 snapshots -- and silently misses the rest)."""
    for page in client.get_paginator(op).paginate(**kw):
        for item in page.get(key, []):
            yield item


def _check(findings, key, fn):
    """Run one check; a failure (e.g. missing IAM permission) is recorded, not fatal."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - reported to the user per check
        import botocore.exceptions
        if isinstance(e, (botocore.exceptions.NoCredentialsError, botocore.exceptions.NoRegionError)):
            raise
        findings[f"{key}_error"] = str(e)


def find_waste(session, region, snapshot_days, idle_days=7, prices=PRICES):
    ec2 = session.client("ec2", region_name=region)
    f = {k: [] for k, _, _ in CATEGORIES}
    ebs = prices["ebs_gb_month"]
    now = datetime.datetime.now(datetime.timezone.utc)

    volumes = list(pages(ec2, "describe_volumes", "Volumes"))  # the first API call: credential/region errors raise here
    vol_by_id = {v["VolumeId"]: v for v in volumes}

    def vol_cost(v):
        return v["Size"] * ebs.get(v["VolumeType"], ebs["gp2"])

    for v in volumes:
        if v["State"] == "available":
            f["unattached_volumes"].append({"id": v["VolumeId"], "size_gb": v["Size"], "type": v["VolumeType"],
                                            "created": v["CreateTime"].isoformat(),
                                            "estimated_monthly_usd": money(vol_cost(v))})
        elif v["VolumeType"] == "gp2":
            f["gp2_volumes"].append({"id": v["VolumeId"], "size_gb": v["Size"], "state": v["State"],
                                     "estimated_monthly_usd": money(v["Size"] * (ebs["gp2"] - ebs["gp3"]))})

    def eips():
        for a in ec2.describe_addresses()["Addresses"]:
            if "AssociationId" not in a:
                f["unassociated_eips"].append({"ip": a.get("PublicIp"), "allocation_id": a.get("AllocationId"),
                                               "estimated_monthly_usd": money(prices["public_ipv4_hour"] * HOURS)})
    _check(f, "unassociated_eips", eips)

    used_images = set()

    def instances():
        for r in pages(ec2, "describe_instances", "Reservations"):
            for i in r["Instances"]:
                state = i["State"]["Name"]
                if state == "terminated":
                    continue
                used_images.add(i.get("ImageId"))
                if state != "stopped":
                    continue
                name = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), None)
                vols = [m["Ebs"]["VolumeId"] for m in i.get("BlockDeviceMappings", []) if "Ebs" in m]
                cost = sum(vol_cost(vol_by_id[v]) for v in vols if v in vol_by_id)
                f["stopped_instances"].append({"id": i["InstanceId"], "type": i["InstanceType"], "name": name,
                                               "volumes": vols, "estimated_monthly_usd": money(cost)})
    _check(f, "stopped_instances", instances)

    def amis_and_snapshots():
        images = list(ec2.describe_images(Owners=["self"])["Images"])
        snap_to_ami = {}
        for img in images:
            snaps = [m["Ebs"]["SnapshotId"] for m in img.get("BlockDeviceMappings", []) if m.get("Ebs", {}).get("SnapshotId")]
            for s in snaps:
                snap_to_ami[s] = img["ImageId"]
            img["_snaps"] = snaps
        snapshots = list(pages(ec2, "describe_snapshots", "Snapshots", OwnerIds=["self"]))
        size = {s["SnapshotId"]: s["VolumeSize"] for s in snapshots}
        cutoff = now - datetime.timedelta(days=snapshot_days)
        for s in snapshots:
            if s["StartTime"] <= cutoff:
                f["old_snapshots"].append({
                    "id": s["SnapshotId"], "size_gb": s["VolumeSize"], "started": s["StartTime"].isoformat(),
                    "description": s.get("Description", ""), "used_by_ami": snap_to_ami.get(s["SnapshotId"]),
                    "estimated_monthly_usd": money(s["VolumeSize"] * prices["snapshot_gb_month"])})
        for img in images:
            if img["ImageId"] in used_images:
                continue
            gb = sum(size.get(s, 0) for s in img["_snaps"])
            f["unused_amis"].append({"id": img["ImageId"], "name": img.get("Name"), "snapshots": img["_snaps"],
                                     "created": img.get("CreationDate"),
                                     "estimated_monthly_usd": money(gb * prices["snapshot_gb_month"])})
    _check(f, "old_snapshots", amis_and_snapshots)

    def nat():
        for n in pages(ec2, "describe_nat_gateways", "NatGateways", Filter=[{"Name": "state", "Values": ["available"]}]):
            f["nat_gateways"].append({"id": n["NatGatewayId"], "vpc_id": n["VpcId"],
                                      "estimated_monthly_usd": money(prices["nat_gateway_hour"] * HOURS)})
    _check(f, "nat_gateways", nat)

    def enis():
        for n in pages(ec2, "describe_network_interfaces", "NetworkInterfaces",
                       Filters=[{"Name": "status", "Values": ["available"]}]):
            public = (n.get("Association") or {}).get("PublicIp")
            f["unattached_network_interfaces"].append({
                "id": n["NetworkInterfaceId"], "description": n.get("Description", ""), "public_ip": public,
                "estimated_monthly_usd": money(prices["public_ipv4_hour"] * HOURS if public else 0)})
    _check(f, "unattached_network_interfaces", enis)

    def load_balancers():
        elbv2 = session.client("elbv2", region_name=region)
        for lb in pages(elbv2, "describe_load_balancers", "LoadBalancers"):
            try:
                tgs = list(pages(elbv2, "describe_target_groups", "TargetGroups", LoadBalancerArn=lb["LoadBalancerArn"]))
            except Exception as e:
                # A load balancer with no target groups attached at all is the most
                # idle kind there is; some API implementations answer that with
                # TargetGroupNotFound instead of an empty list.
                if getattr(e, "response", {}).get("Error", {}).get("Code") != "TargetGroupNotFound":
                    raise
                tgs = []
            healthy = any(h["TargetHealth"]["State"] == "healthy" for tg in tgs
                          for h in elbv2.describe_target_health(TargetGroupArn=tg["TargetGroupArn"])["TargetHealthDescriptions"])
            if not healthy:
                f["idle_load_balancers"].append({
                    "name": lb["LoadBalancerName"], "type": lb["Type"], "arn": lb["LoadBalancerArn"],
                    "estimated_monthly_usd": money(prices["lb_hour"].get(lb["Type"], 0.0225) * HOURS)})
        elb = session.client("elb", region_name=region)
        for lb in pages(elb, "describe_load_balancers", "LoadBalancerDescriptions"):
            states = elb.describe_instance_health(LoadBalancerName=lb["LoadBalancerName"])["InstanceStates"]
            if not any(s["State"] == "InService" for s in states):
                f["idle_load_balancers"].append({
                    "name": lb["LoadBalancerName"], "type": "classic", "arn": None,
                    "estimated_monthly_usd": money(prices["lb_hour"]["classic"] * HOURS)})
    _check(f, "idle_load_balancers", load_balancers)

    def rds_instances():
        rds = session.client("rds", region_name=region)
        cw = session.client("cloudwatch", region_name=region)
        for db in pages(rds, "describe_db_instances", "DBInstances"):
            entry = {"id": db["DBInstanceIdentifier"], "class": db["DBInstanceClass"],
                     "storage_gb": db.get("AllocatedStorage"), "multi_az": db.get("MultiAZ"),
                     "status": db.get("DBInstanceStatus")}
            points = cw.get_metric_statistics(
                Namespace="AWS/RDS", MetricName="DatabaseConnections",
                Dimensions=[{"Name": "DBInstanceIdentifier", "Value": db["DBInstanceIdentifier"]}],
                StartTime=now - datetime.timedelta(days=idle_days), EndTime=now + datetime.timedelta(hours=1), Period=86400,
                Statistics=["Maximum"])["Datapoints"]
            peak = max((p["Maximum"] for p in points), default=0)
            entry["max_connections"] = peak
            # "no connections for N days" needs metrics that cover the N days: a database created
            # yesterday, or one CloudWatch has no data for, has not been idle for N days
            first = min((p["Timestamp"] for p in points), default=None)
            covered = first is not None and first <= now - datetime.timedelta(days=max(idle_days - 1, 0))
            if peak == 0 and not covered:
                entry["note"] = ("no DatabaseConnections metrics" if first is None else
                                 "metrics only cover %.1f day(s)" % ((now - first).total_seconds() / 86400)) + \
                                " of the last %d" % idle_days
            if peak == 0 and covered and db.get("DBInstanceStatus") == "available":
                storage = (db.get("AllocatedStorage") or 0) * ebs["gp2"]
                entry["estimated_monthly_usd"] = None  # instance hours depend on class/engine: see the RDS price list
                entry["storage_monthly_usd"] = money(storage)
                entry["idle_days"] = idle_days
                f["idle_rds_instances"].append(entry)
            else:
                f["rds_instances_for_review"].append(entry)
    _check(f, "idle_rds_instances", rds_instances)

    def log_groups():
        logs = session.client("logs", region_name=region)
        for g in pages(logs, "describe_log_groups", "logGroups"):
            stored = g.get("storedBytes") or 0
            if stored == 0:
                f["empty_log_groups"].append({"name": g["logGroupName"], "estimated_monthly_usd": 0})
            elif not g.get("retentionInDays"):
                f["log_groups_without_retention"].append({
                    "name": g["logGroupName"], "stored_gb": round(stored / 1e9, 3),
                    "estimated_monthly_usd": money(stored / 1e9 * prices["cloudwatch_logs_gb_month"])})
    _check(f, "empty_log_groups", log_groups)

    # the same dollars must not be counted twice in the total: a stopped instance's gp2 volume
    # (its whole cost is already in stopped_instances) and an old snapshot that belongs to an
    # unused AMI (already in unused_amis) stay listed but are marked and left out of the sum
    stopped_vols = {v for i in f["stopped_instances"] for v in i["volumes"]}
    for v in f["gp2_volumes"]:
        if v["id"] in stopped_vols:
            v["counted_in"] = "stopped_instances"
    ami_snaps = {s for a in f["unused_amis"] for s in a["snapshots"]}
    for snap in f["old_snapshots"]:
        if snap["id"] in ami_snaps:
            snap["counted_in"] = "unused_amis"
    f["estimated_monthly_usd"] = money(sum(i.get("estimated_monthly_usd") or 0
                                           for k, _, gate in CATEGORIES if gate for i in f[k]
                                           if "counted_in" not in i))
    return f


def enabled_regions(session, region):
    ec2 = session.client("ec2", region_name=region or "us-east-1")
    regs = ec2.describe_regions(Filters=[{"Name": "opt-in-status", "Values": ["opt-in-not-required", "opted-in"]}])
    return sorted(r["RegionName"] for r in regs["Regions"])


def print_report(findings, region=None):
    if region:
        print(f"\n##### {region}  (estimated waste ~${findings.get('estimated_monthly_usd') or 0:,.2f}/month)")

    def section(title, items, fmt, key=None):
        print(f"\n=== {title} ({len(items)}) ===")
        err = findings.get(f"{key}_error") if key else None
        if err:
            # The check itself failed (e.g. missing IAM permission): say so instead
            # of printing "(none found)", which would read as a clean result.
            print(f"  (check FAILED, results incomplete: {err})")
        if not items:
            if not err:
                print("  (none found)")
            return
        for it in items:
            cost = it.get("estimated_monthly_usd")
            note = f" (already counted in {it['counted_in'].replace('_', ' ')})" if it.get("counted_in") else ""
            print("  " + fmt(it) + (f"   ~${cost:,.2f}/mo{note}" if cost else ""))

    fmts = {
        "unattached_volumes": lambda v: f"{v['id']}  {v['size_gb']}GB {v['type']}  created {v['created']}",
        "gp2_volumes": lambda v: f"{v['id']}  {v['size_gb']}GB gp2 ({v['state']}) -> gp3 saves",
        "unassociated_eips": lambda a: f"{a['ip']}  ({a['allocation_id']})",
        "stopped_instances": lambda i: f"{i['id']}  {i['type']}  name={i['name']}",
        "old_snapshots": lambda s: f"{s['id']}  {s['size_gb']}GB  started {s['started']}  {s['description']}"
                                   + (f"  (AMI {s['used_by_ami']})" if s.get("used_by_ami") else ""),
        "unused_amis": lambda a: f"{a['id']}  {a['name']}  snapshots={','.join(a['snapshots']) or '-'}",
        "nat_gateways": lambda n: f"{n['id']}  vpc={n['vpc_id']}",
        "idle_load_balancers": lambda lb: f"{lb['name']}  ({lb['type']})",
        "idle_rds_instances": lambda d: f"{d['id']}  {d['class']}  {d['storage_gb']}GB  0 connections in {d['idle_days']}d"
                                        f"  (storage ~${d['storage_monthly_usd']:,.2f}/mo + instance hours)",
        "rds_instances_for_review": lambda d: f"{d['id']}  {d['class']}  {d['storage_gb']}GB  multi_az={d['multi_az']}"
                                              f"  peak connections={d.get('max_connections')}"
                                              + (f"  ({d['note']})" if d.get("note") else ""),
        "unattached_network_interfaces": lambda n: f"{n['id']}  {n['description']}" + (f"  public {n['public_ip']}" if n.get("public_ip") else ""),
        "empty_log_groups": lambda g: g["name"],
        "log_groups_without_retention": lambda g: f"{g['name']}  {g['stored_gb']}GB",
    }
    errkey = {"gp2_volumes": None, "unused_amis": "old_snapshots", "rds_instances_for_review": "idle_rds_instances",
              "log_groups_without_retention": "empty_log_groups"}
    for key, title, _ in CATEGORIES:
        section(title, findings[key], fmts[key], key=errkey.get(key, key))


HIGH_USD = 50   # --fail-on severity: a finding costing at least this much per month is high ...
MEDIUM_USD = 10  # ... at least this much (or an idle RDS instance, whose instance hours are not in the estimate) medium

ERRANT_CLI_INFO = {  # read by ci/gen_tools_table.py and ci/conformance.py (docs/CLI-STANDARD.md)
    "network": True,
    "unreachable_exit": 2,
    "fail_on_aliases": {},
    "legacy_flags": [],
    "no_fail_on": None,
}

EXAMPLES = """\
Examples:
  $ aws-waste-finder --region us-east-1
  $ aws-waste-finder --all-regions --json
  $ aws-waste-finder --all-regions --min-savings 50
  $ aws-waste-finder --region eu-west-1 --fail-on high --timeout 20

Failing:
  Each finding that counts toward the exit code has a severity from its
  estimated monthly cost: high = $50 or more, medium = $10 or more (an idle RDS
  instance is at least medium), low = anything else. --fail-on low (the
  default) exits 1 for any such finding, as before there was a --fail-on.
  --min-savings USD stays: exit 1 needs both the --fail-on level and a monthly
  total of at least USD. Informational lists never count.

Exit codes:
  0  nothing at or above the failing level (or total below --min-savings)
  1  waste found
  2  usage or input error; also (legacy, removed in the next major version)
     no region or credentials, AWS cannot be reached, every region failed
  3  unexpected error
"""


def build_parser():
    p = ErrantParser(
        prog=PROG,
        description="Find common silent AWS cost drains (read-only, report only).",
        epilog=EXAMPLES)
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    tgt = p.add_argument_group("Target")
    tgt.add_argument("--profile", default=None, metavar="NAME",
                     help="AWS named profile (default: default credentials chain)")
    tgt.add_argument("--region", action="append", default=None, metavar="REGION",
                     help="AWS region to scan (repeatable; default: from profile/env)")
    tgt.add_argument("--all-regions", action="store_true", help="scan every region enabled for the account")
    chk = p.add_argument_group("Checks")
    chk.add_argument("--days", type=int, default=90, metavar="N", help="flag snapshots older than N days (default: 90)")
    chk.add_argument("--idle-days", type=int, default=7, metavar="N",
                     help="RDS with no connections for N days counts as idle (default: 7)")
    chk.add_argument("--prices", metavar="FILE", help="JSON file overriding the bundled us-east-1 prices")
    out = p.add_argument_group("Output")
    out.add_argument("--json", action="store_true", help="print one JSON document instead of a human report")
    out.add_argument("-q", "--quiet", action="store_true",
                     help="print nothing on stdout; the exit code (and errors on stderr) are the result")
    fail = p.add_argument_group("Failing")
    errant_add_fail_on(fail, "low", {}, what="a finding",
                       extra="Severity by estimated monthly cost: high $50+, medium $10+, low the rest.")
    fail.add_argument("--min-savings", type=float, default=0, metavar="USD",
                      help="exit 1 only when the estimated monthly waste is at least USD (default: any finding)")
    net = p.add_argument_group("Network")
    errant_add_timeout(net, DEFAULT_TIMEOUT, "each AWS request")
    return p


def finding_severity(key, item):
    """high | medium | low for one finding that counts toward the exit code (docs: README, --help)."""
    cost = item.get("estimated_monthly_usd") or 0
    if cost >= HIGH_USD:
        return "high"
    if cost >= MEDIUM_USD or key == "idle_rds_instances":
        return "medium"
    return "low"


def exit_code_for(results, total, fail_on, min_savings):
    """1 when a finding that counts toward the exit code is at or above `fail_on` and the total reaches
    --min-savings, else 0. fail_on 'low' (the default) is any finding: the behaviour before --fail-on."""
    if total < min_savings:
        return 0
    return 1 if any(errant_severity_reaches(finding_severity(k, i), fail_on)
                    for r in results.values() for k, _, gate in CATEGORIES if gate for i in r[k]) else 0


class TimedSession(object):
    """The boto3 session, with --timeout applied as connect and read timeout of every client."""

    def __init__(self, session, timeout):
        self._session = session
        self._config = botocore.config.Config(connect_timeout=timeout, read_timeout=timeout)
        self.region_name = session.region_name

    def client(self, service, region_name=None):
        return self._session.client(service, region_name=region_name, config=self._config)


# BEGIN errant_cli
# Shared command-line block of the Errant Solutions free tools (stdlib only; tested on Python 3.7 to 3.14).
# Source of truth: errant-solutions-web/ci/errant_cli.py. It is vendored between the BEGIN/END markers
# into every single-file tool by ci/sync-errant-cli.py: do not edit the copy in a tool, edit the source
# and run the sync. Standard: errant-solutions-web/docs/CLI-STANDARD.md.
import argparse as _ec_argparse
import difflib as _ec_difflib
import os as _ec_os
import re as _ec_re
import shutil as _ec_shutil
import sys as _ec_sys
import textwrap as _ec_textwrap

ERRANT_CLI_VERSION = 1
ERRANT_HELP_COLUMNS = 80
ERRANT_FAIL_ON = ("high", "medium", "low", "never")


def errant_error(prog, what, todo):
    """The one error style: `<command>: error: <what> (<what to do>)` on stderr. Returns the line."""
    line = "%s: error: %s (%s)" % (prog, what, todo)
    print(line, file=_ec_sys.stderr)
    return line


def errant_selftest():
    """Call first thing in main(): ERRANT_SELFTEST_CRASH=1 forces an unexpected error, so exit code 3 is testable."""
    if _ec_os.environ.get("ERRANT_SELFTEST_CRASH"):
        raise RuntimeError("forced by ERRANT_SELFTEST_CRASH")


def errant_unexpected(prog, exc):
    """The one line for an unexpected error (no traceback); returns the exit code 3."""
    errant_error(prog, "unexpected %s: %s" % (type(exc).__name__, exc),
                 "this is a bug in %s, please report it at https://errant.solutions/contact.html" % prog)
    return 3


def errant_legacy_exit(code, reason):
    """One stderr line for an exit code kept for existing scripts, e.g. `exit 2 (legacy: unreachable target)`."""
    print("exit %d (legacy: %s)" % (code, reason), file=_ec_sys.stderr)


def errant_positive_seconds(text):
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not value > 0 or value != value or value == float("inf"):
        raise _ec_argparse.ArgumentTypeError("must be a number of seconds above 0, e.g. 10")
    return value


def errant_add_timeout(parser, default=10.0, what="each network request"):
    """`--timeout SECONDS` for every tool that talks to the network."""
    return parser.add_argument("--timeout", type=errant_positive_seconds, default=default, metavar="SECONDS",
                               help="give up on %s after SECONDS (default %g)" % (what, default))


def errant_add_fail_on(parser, default, aliases=None, what="a finding", extra=""):
    """The one `--fail-on` flag: high|medium|low|never. `aliases` maps a legacy value onto one of them
    (accepted, documented in --help, same exit code as before). Read it with errant_fail_on(args.fail_on, aliases)."""
    aliases = dict(aliases or {})
    note = ""
    if aliases:
        note = " Also accepted: %s." % ", ".join("%s (= %s)" % (k, v) for k, v in sorted(aliases.items()))
    return parser.add_argument(
        "--fail-on", choices=list(ERRANT_FAIL_ON) + sorted(aliases), default=default,
        metavar="{%s}" % ",".join(ERRANT_FAIL_ON),
        help="exit 1 when %s is at or above this severity; never = always exit 0 for findings "
             "(default %s).%s%s" % (what, default, note, (" " + extra) if extra else ""))


def errant_fail_on(value, aliases=None):
    """Map an accepted alias onto high|medium|low|never."""
    return (aliases or {}).get(value, value)


def errant_severity_reaches(severity, fail_on):
    """True when `severity` (high|medium|low, any case) is at or above the canonical `fail_on` threshold."""
    if fail_on == "never":
        return False
    order = {"low": 1, "medium": 2, "high": 3}
    return order.get(str(severity).lower(), 0) >= order[fail_on]


class ErrantFormatter(_ec_argparse.RawDescriptionHelpFormatter):
    """Help at most 80 columns wide, whatever the terminal says; description and epilog are wrapped per
    paragraph (a paragraph with an indented line, such as `Examples:` or `Exit codes:` blocks, is kept as written); a long {a,b,c} choice list is
    shown as the option's name in the usage and spelled out in its help text."""

    def __init__(self, prog, indent_increment=2, max_help_position=24, width=None):
        if width is None:
            width = min(_ec_shutil.get_terminal_size().columns, ERRANT_HELP_COLUMNS) - 2
        super().__init__(prog, indent_increment, max_help_position, width)

    def _fill_text(self, text, width, indent):
        out = []
        for para in _ec_re.split(r"\n\s*\n", text.strip("\n")):
            lines = para.split("\n")
            if lines[0][:1] in (" ", "\t", "$") or any(ln[:1] in (" ", "\t") for ln in lines[1:]):
                out.append("\n".join(indent + ln if ln.strip() else ln for ln in lines))
            else:
                out.append(_ec_textwrap.fill(" ".join(p.strip() for p in lines), max(width, 20), initial_indent=indent,
                                             subsequent_indent=indent, break_long_words=False, break_on_hyphens=False))
        return "\n\n".join(out)

    @staticmethod
    def _long_choices(action):
        return (action.metavar is None and action.choices is not None
                and len(",".join(str(c) for c in action.choices)) > 24)

    def _metavar_formatter(self, action, default_metavar):
        if self._long_choices(action):
            name = action.dest.upper() if action.option_strings else action.dest
            return lambda tuple_size: (name,) * tuple_size
        return super()._metavar_formatter(action, default_metavar)

    def _get_help_string(self, action):
        text = action.help or ""
        if self._long_choices(action):
            text += " (one of: %s)" % ", ".join(str(c) for c in action.choices)
        return text


class ErrantParser(_ec_argparse.ArgumentParser):
    """argparse with the Errant standard behaviour: no abbreviations, did-you-mean for flags and choices,
    help on stderr and exit 2 when nothing (or a required argument) is given, errors in the one style
    `<command>: error: <what> (<what to do>)`, exit code 2 for every usage error."""

    def __init__(self, *args, **kwargs):
        # no allow_abbrev=False: before Python 3.8 it also refuses `-n5` and `-vq`; _ec_check_flags rejects abbreviations itself
        kwargs.setdefault("formatter_class", ErrantFormatter)
        self._ec_help_on_empty = kwargs.pop("help_on_empty", True)
        super().__init__(*args, **kwargs)

    # -- helpers -------------------------------------------------------------------------------------------
    def _ec_flags(self):
        return sorted(f for a in self._actions if a.help != _ec_argparse.SUPPRESS for f in a.option_strings if f.startswith("--"))

    def _ec_known(self):
        return {f for a in self._actions for f in a.option_strings}

    def _ec_hint(self):
        return "run `%s --help`" % self.prog

    def fail(self, what, todo=None):
        """Usage error from tool code: `<command>: error: <what> (<todo>)`, exit 2."""
        errant_error(self.prog, what, todo or self._ec_hint())
        _ec_sys.exit(2)

    def _ec_check_flags(self, args):
        """Unknown flags are reported first (before a missing required argument hides them)."""
        known = self._ec_known()
        for tok in args:
            if tok == "--":
                return
            if not tok.startswith("-") or tok == "-" or _ec_re.match(r"^-\d", tok):
                continue
            name = tok.split("=", 1)[0] if tok.startswith("--") else tok[:2]
            if name in known:
                continue
            near = [f for f in self._ec_flags() if name.startswith("--") and f.startswith(name)][:3]  # an abbreviation
            near = near or _ec_difflib.get_close_matches(name, self._ec_flags(), n=2, cutoff=0.6)
            todo = ("did you mean %s? run `%s --help` for all options" % (" or ".join(near), self.prog)
                    if near else self._ec_hint() + " for the options")
            self.fail("unknown option %s" % name, todo)

    # -- argparse hooks ------------------------------------------------------------------------------------
    def parse_known_args(self, args=None, namespace=None):
        argv = list(_ec_sys.argv[1:] if args is None else args)
        if not argv and self._ec_help_on_empty and self.prefix_chars:
            self.print_help(_ec_sys.stderr)
            _ec_sys.exit(2)
        self._ec_check_flags(argv)
        return super().parse_known_args(argv, namespace)

    def error(self, message):
        m = _ec_re.match(r"the following arguments are required: (.*)$", message)
        if m:
            self.print_help(_ec_sys.stderr)
            print(file=_ec_sys.stderr)
            self.fail("missing required argument: %s" % m.group(1), "see the usage above")
        m = _ec_re.match(r"unrecognized arguments: (.*)$", message)
        if m:
            self.fail("unexpected argument %s" % m.group(1).split()[0], self._ec_hint())
        m = _ec_re.match(r"argument (.+?): invalid choice: '?(.*?)'? \(choose from (.*)\)$", message)
        if m:
            names, bad, shown = m.groups()
            choices = [c.strip().strip("'") for c in shown.split(", ")]
            near = _ec_difflib.get_close_matches(bad, choices, n=2, cutoff=0.5)
            near = near or [c for c in choices if c.lower() == bad.lower()]
            lead = "did you mean %s? " % " or ".join("'%s'" % n for n in near) if near else ""
            self.fail("invalid value '%s' for %s" % (bad, names.split("/")[0]),
                      "%schoose from %s" % (lead, ", ".join(choices)))
        m = _ec_re.match(r"argument (.+?): expected (one argument|at least one argument|\d+ arguments?)$", message)
        if m:
            self.fail("%s needs a value" % m.group(1).split("/")[0], "for example `%s %s VALUE`; %s"
                      % (self.prog, m.group(1).split("/")[0], self._ec_hint()))
        m = _ec_re.match(r"argument (.+?): invalid (int|float|\w+) value: '?(.*?)'?$", message)
        if m:
            kind = {"int": "a whole number", "float": "a number"}.get(m.group(2), "a " + m.group(2))
            self.fail("invalid value '%s' for %s" % (m.group(3), m.group(1).split("/")[0]), "expected " + kind)
        m = _ec_re.match(r"argument (.+?): (.*)$", message)
        if m:
            self.fail("%s: %s" % (m.group(1).split("/")[0], m.group(2)), self._ec_hint())
        self.fail(message, self._ec_hint())
# END errant_cli


def main(argv=None):
    """Entry point. Any unexpected exception is a runtime error (exit 3), never a bare traceback exit 1."""
    try:
        errant_selftest()
        return _main(argv)
    except Exception as exc:  # SystemExit (argparse usage errors, exit 2) is not an Exception
        return errant_unexpected(PROG, exc)


def _aws_failed(what, todo):
    """An AWS-side failure: one error line, and the legacy exit 2 kept for existing scripts."""
    errant_error(PROG, what, todo)
    errant_legacy_exit(2, "unreachable target")
    return 2


def _main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    if boto3 is None:
        p.fail("boto3 is not installed", "install it with: pip install boto3")

    prices = PRICES
    if args.prices:
        try:
            with open(args.prices) as fh:
                prices = dict(PRICES, **json.load(fh))
        except (OSError, ValueError) as e:
            p.fail(f"cannot use --prices {args.prices}: {e}", "give a readable JSON file of prices")

    import botocore.exceptions
    try:
        session = boto3.Session(profile_name=args.profile) if args.profile else boto3.Session()
        session = TimedSession(session, args.timeout)
        if args.all_regions:
            regions = enabled_regions(session, (args.region or [None])[0] or session.region_name)
        else:
            regions = args.region or [session.region_name]
        if not regions or regions == [None]:
            raise botocore.exceptions.NoRegionError()

        def scan(region):
            return find_waste(session, region, args.days, args.idle_days, prices)

        results, errors = {}, {}
        if len(regions) == 1:
            results[regions[0]] = scan(regions[0])
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futs = {pool.submit(scan, r): r for r in regions}
                for fut in concurrent.futures.as_completed(futs):
                    r = futs[fut]
                    try:
                        results[r] = fut.result()
                    except botocore.exceptions.ClientError as e:
                        errors[r] = "%s: %s" % (e.response.get("Error", {}).get("Code", "Unknown"),
                                                e.response.get("Error", {}).get("Message", str(e)))
            if not results:
                raise RuntimeError("every region failed: " + "; ".join(f"{r} ({e})" for r, e in sorted(errors.items())))
    except botocore.exceptions.NoRegionError:
        return _aws_failed("no AWS region configured",
                           "pass --region us-east-1 (or whichever region you use) or --all-regions, "
                           "or set one in your AWS profile/config or AWS_DEFAULT_REGION")
    except botocore.exceptions.NoCredentialsError:
        return _aws_failed("no AWS credentials found",
                           "configure them with `aws configure`, or use --profile NAME, env vars or an instance role")
    except botocore.exceptions.ProfileNotFound as e:
        return _aws_failed(str(e).rstrip("."), "check the name with `aws configure list-profiles`")
    except botocore.exceptions.ClientError as e:
        code = e.response.get("Error", {}).get("Code", "Unknown")
        msg = e.response.get("Error", {}).get("Message", str(e))
        return _aws_failed(f"AWS API call failed ({code}): {msg}",
                           "check the credentials and the IAM permissions listed in the README")
    except botocore.exceptions.BotoCoreError as e:
        return _aws_failed(f"AWS SDK error: {e}", "check the network, the endpoint and --timeout")
    except RuntimeError as e:
        return _aws_failed(str(e), "check the credentials, the IAM permissions and --timeout")

    total = money(sum(r["estimated_monthly_usd"] or 0 for r in results.values()))
    flagged = sum(len(r[k]) for r in results.values() for k, _, gate in CATEGORIES if gate)
    code = exit_code_for(results, total, errant_fail_on(args.fail_on), args.min_savings)
    out = {"schema_version": 1, "tool": "aws-waste-finder", "version": __version__, "exit_code": code,
           "regions": {k: results[k] for k in sorted(results)},
           "region_errors": errors, "estimated_monthly_usd": total,
           "prices": "bundled us-east-1 list prices" if prices is PRICES else "from " + args.prices}
    if args.quiet:
        pass
    elif args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        for r in sorted(results):
            print_report(results[r], r)
        for r, e in sorted(errors.items()):
            print(f"\n##### {r}: scan FAILED ({e})")
        print(f"\nTotal: {flagged} finding(s), estimated waste ~${total:,.2f}/month across {len(results)} region(s) "
              "(us-east-1 list prices; RDS instance hours not included)")
    return code


if __name__ == "__main__":
    sys.exit(main())
