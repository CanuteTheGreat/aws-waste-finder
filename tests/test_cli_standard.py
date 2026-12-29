"""docs/CLI-STANDARD.md in this tool: --fail-on, --timeout, errors, no-argument help, width of --help.

End to end against moto's server on 127.0.0.1 (see test_aws_waste_finder.py) or a local socket; no mocks of the
network. The severity helpers are also pinned in-process."""
import contextlib
import io
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

import test_aws_waste_finder as T
import test_waste_contract as W


def setUpModule():
    T.setUpModule()


def tearDownModule():
    T.tearDownModule()


class StandardBase(T.Base):
    def cli(self, *a, env=None):
        p = T.run(*a, env=env)
        return p.returncode, p.stdout, p.stderr

    def low_waste(self):
        self.ec2.allocate_address(Domain="vpc")  # $3.65/month: low

    def medium_waste(self):
        self.ec2.create_volume(AvailabilityZone=T.REGION + "a", Size=200, VolumeType="gp3")  # $16/month

    def high_waste(self):
        self.ec2.create_volume(AvailabilityZone=T.REGION + "a", Size=1000, VolumeType="gp2")  # $100/month


class TestFailOn(StandardBase):
    def codes(self, *extra):
        return {v: self.cli("--fail-on", v, *extra)[0] for v in ("high", "medium", "low", "never")}

    def test_default_is_low_and_equals_the_behaviour_before_fail_on(self):
        self.assertEqual(self.cli()[0], 0)  # nothing found
        self.low_waste()
        self.assertEqual(self.cli()[0], 1)  # any finding
        self.assertEqual(self.cli("--fail-on", "low")[0], 1)

    def test_every_value_on_a_low_finding(self):
        self.low_waste()
        self.assertEqual(self.codes(), {"high": 0, "medium": 0, "low": 1, "never": 0})

    def test_every_value_on_a_medium_finding(self):
        self.medium_waste()
        self.assertEqual(self.codes(), {"high": 0, "medium": 1, "low": 1, "never": 0})

    def test_every_value_on_a_high_finding(self):
        self.high_waste()
        self.assertEqual(self.codes(), {"high": 1, "medium": 1, "low": 1, "never": 0})

    def test_clean_account_is_0_for_every_value(self):
        self.assertEqual(self.codes(), {"high": 0, "medium": 0, "low": 0, "never": 0})

    def test_never_still_reports_and_json_exit_code_matches(self):
        self.high_waste()
        rc, out, err = self.cli("--fail-on", "never", "--json")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["exit_code"], 0)
        self.assertEqual(len(doc["regions"][T.REGION]["unattached_volumes"]), 1)
        self.assertIn("Total: 1 finding(s)", self.cli("--fail-on", "never")[1])

    def test_min_savings_keeps_its_meaning_and_combines_with_fail_on(self):
        self.low_waste()  # $3.65
        self.assertEqual(self.cli("--min-savings", "5")[0], 0)                       # as before --fail-on existed
        self.assertEqual(self.cli("--min-savings", "3")[0], 1)
        self.assertEqual(self.cli("--fail-on", "low", "--min-savings", "5")[0], 0)   # both must hold
        self.assertEqual(self.cli("--fail-on", "low", "--min-savings", "3")[0], 1)
        self.high_waste()  # $103.65 in total
        self.assertEqual(self.cli("--fail-on", "high", "--min-savings", "100")[0], 1)
        self.assertEqual(self.cli("--fail-on", "high", "--min-savings", "1000")[0], 0)
        self.assertEqual(self.cli("--fail-on", "never", "--min-savings", "1")[0], 0)

    def test_a_typo_in_the_value_is_suggested(self):
        rc, out, err = self.cli("--fail-on", "hihg")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("aws-waste-finder: error: invalid value 'hihg' for --fail-on (did you mean 'high'? "
                      "choose from high, medium, low, never)", err)

    def test_the_help_gives_the_default_and_the_severity_rule(self):
        out = self.cli("--help")[1]
        flat = " ".join(out.split())
        self.assertIn("never = always exit 0 for findings (default low)", flat)
        self.assertIn("high = $50 or more, medium = $10 or more", flat)


class TestSeverityHelpers(unittest.TestCase):
    def setUp(self):
        self.m = W.load_tool()

    def test_thresholds_are_inclusive(self):
        sev = self.m.finding_severity
        self.assertEqual([sev("unattached_volumes", {"estimated_monthly_usd": x}) for x in (0, 9.99, 10, 49.99, 50, 5000)],
                         ["low", "low", "medium", "medium", "high", "high"])

    def test_an_idle_rds_instance_without_estimate_is_at_least_medium(self):
        sev = self.m.finding_severity
        self.assertEqual(sev("idle_rds_instances", {"estimated_monthly_usd": None, "storage_monthly_usd": 2.0}), "medium")
        self.assertEqual(sev("idle_rds_instances", {"estimated_monthly_usd": 80}), "high")
        self.assertEqual(sev("stopped_instances", {"estimated_monthly_usd": None}), "low")

    def test_only_findings_that_count_toward_the_exit_code_can_fail(self):
        f = W.findings_for(self.m)
        f["unattached_network_interfaces"] = [{"id": "eni-1", "estimated_monthly_usd": 500}]  # informational list
        self.assertEqual(self.m.exit_code_for({"r": f}, 500, "low", 0), 0)
        f["unassociated_eips"] = [{"ip": "x", "estimated_monthly_usd": 3.65}]
        self.assertEqual(self.m.exit_code_for({"r": f}, 503.65, "low", 0), 1)
        self.assertEqual(self.m.exit_code_for({"r": f}, 503.65, "medium", 0), 0)
        self.assertEqual(self.m.exit_code_for({"r": f}, 503.65, "never", 0), 0)

    def test_exit_code_matches_the_old_rule_for_the_default(self):
        # old rule: 1 if flagged and total >= min_savings else 0
        for flagged, total, minimum in ((0, 0, 0), (1, 3.65, 0), (1, 3.65, 3.65), (1, 3.65, 3.66), (2, 0, 0), (0, 40, 1)):
            f = W.findings_for(self.m, total, flagged)
            old = 1 if flagged and total >= minimum else 0
            self.assertEqual(self.m.exit_code_for({"r": f}, total, "low", minimum), old, (flagged, total, minimum))


class TestTimeout(StandardBase):
    def silent_server(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        held = []
        stop = threading.Event()

        def serve():
            srv.settimeout(0.2)
            while not stop.is_set():
                try:
                    held.append(srv.accept()[0])  # accepts, reads nothing, answers nothing
                except socket.timeout:
                    pass
                except OSError:
                    return

        t = threading.Thread(target=serve, daemon=True)
        t.start()

        def close():
            stop.set()
            t.join(5)
            for c in held:
                c.close()
            srv.close()
        self.addCleanup(close)
        return srv.getsockname()[1]

    def test_timeout_limits_each_request(self):
        port = self.silent_server()
        env = T.base_env(AWS_ENDPOINT_URL="http://127.0.0.1:%d" % port, AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
        t0 = time.time()
        rc, out, err = self.cli("--timeout", "1", env=env)
        took = time.time() - t0
        self.assertEqual((rc, out), (2, ""))
        self.assertLess(took, 20, err)
        self.assertIn("aws-waste-finder: error: AWS SDK error: ", err)
        self.assertIn("timeout", err.lower())
        self.assertIn("exit 2 (legacy: unreachable target)", err)

    def test_the_value_reaches_every_client_as_connect_and_read_timeout(self):
        s = W.Session()
        seen = []

        def find(session, region, *a):
            seen.append(session.client("ec2", region_name=region))
            return W.findings_for(self.m)
        self.m = W.load_tool()
        for argv, want in ((["--region", "r", "--timeout", "7"], 7), (["--region", "r", "--timeout", "0.5"], 0.5),
                           (["--region", "r"], 60)):
            s.configs.clear()
            W.run_main(self.m, argv, session=s, find=find)
            cfg = s.configs[0]
            self.assertEqual((cfg.connect_timeout, cfg.read_timeout), (want, want), argv)

    def test_all_regions_listing_uses_it_too(self):
        self.m = W.load_tool()
        s = W.Session(ec2=W.Fake(describe_regions={"Regions": [{"RegionName": "a-1"}]}))
        W.run_main(self.m, ["--all-regions", "--region", "a-1", "--timeout", "3"], session=s,
                   find=lambda *a: W.findings_for(self.m))
        self.assertEqual(s.configs[0].read_timeout, 3)

    def test_bad_values_are_usage_errors(self):
        for bad in ("0", "-1", "soon", "nan", "inf"):
            rc, out, err = self.cli("--timeout", bad)
            self.assertEqual((rc, out), (2, ""), bad)
            self.assertIn("aws-waste-finder: error: --timeout: must be a number of seconds above 0", err)

    def test_help_names_the_default(self):
        self.assertIn("--timeout SECONDS", self.cli("--help")[1])
        self.assertIn("(default 60)", " ".join(self.cli("--help")[1].split()))


class TestErrorsAndHelp(StandardBase):
    def test_no_arguments_print_the_help_on_stderr_and_exit_2(self):
        import subprocess
        import sys
        p = subprocess.run([sys.executable, T.TOOL], capture_output=True, text=True, env=T.base_env(), timeout=60)
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertTrue(p.stderr.startswith("usage: aws-waste-finder"), p.stderr)
        self.assertIn("Exit codes:", p.stderr)

    def test_a_typo_in_a_flag_is_suggested_and_abbreviations_are_rejected(self):
        rc, out, err = self.cli("--regon", "x")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("unknown option --regon (did you mean --region or --all-regions?", err)
        rc, out, err = self.cli("--min-sav", "5")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("aws-waste-finder: error: unknown option --min-sav", err)

    def test_help_is_at_most_80_columns_wide(self):
        for cols in ("80", "200"):
            p = T.run("--help", env=T.base_env(COLUMNS=cols, NO_COLOR="1"))
            self.assertEqual(p.returncode, 0)
            self.assertLessEqual(max(len(ln) for ln in p.stdout.splitlines()), 80, p.stdout)
        self.assertEqual(p.stdout.count("\n  $ aws-waste-finder"), 4)

    def test_unexpected_error_is_one_line_and_exit_3(self):
        rc, out, err = self.cli(env=T.base_env(ERRANT_SELFTEST_CRASH="1"))
        self.assertEqual((rc, out), (3, ""))
        self.assertTrue(err.startswith("aws-waste-finder: error: unexpected RuntimeError: "), err)
        self.assertEqual(err.count("\n"), 1)

    def test_unreachable_endpoint_keeps_exit_2_and_says_it_is_legacy(self):
        port = T._free_port()
        env = T.base_env(AWS_ENDPOINT_URL="http://127.0.0.1:%d" % port, AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
        rc, out, err = self.cli("--timeout", "2", env=env)
        self.assertEqual((rc, out), (2, ""))
        self.assertEqual(err.splitlines()[-1], "exit 2 (legacy: unreachable target)")
        self.assertEqual(len(err.splitlines()), 2, err)

    def test_missing_prices_file_error_has_a_todo(self):
        rc, out, err = self.cli("--prices", "/nonexistent/p.json")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("(give a readable JSON file of prices)", err)


if __name__ == "__main__":
    unittest.main()
