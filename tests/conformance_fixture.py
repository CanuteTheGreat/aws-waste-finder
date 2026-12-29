#!/usr/bin/env python3
"""Fixtures for ci/conformance.py (docs/CLI-STANDARD.md E8): prints one JSON line with the cases, then waits for stdin to close.

A fake AWS account, no network and no real AWS: moto's server on 127.0.0.1, fake credentials (AKIAFAKE...), and a
throw-away AWS config file whose profiles point at endpoints on 127.0.0.1 (profile `live` = the moto server,
profile `dead` = a closed local port). Needs boto3 and moto (ci/setup.sh installs both)."""
import json
import os
import socket
import sys

import boto3
from moto.server import ThreadedMotoServer

work = sys.argv[1]
os.makedirs(work, exist_ok=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


port, closed = free_port(), free_port()
server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
server.start()
try:
    # waste lives in eu-west-1 only (an Elastic IP nobody uses); us-west-2 stays clean
    ec2 = boto3.client("ec2", region_name="eu-west-1", endpoint_url="http://127.0.0.1:%d" % port,
                       aws_access_key_id="AKIAFAKEFAKEFAKEFAKE", aws_secret_access_key="fakefakefakefakefakefake")
    ec2.allocate_address(Domain="vpc")
    config = os.path.join(work, "aws-config")
    with open(config, "w") as fh:
        # a named profile ignores AWS_ACCESS_KEY_ID, so the fake keys are in the profiles too
        for name, endpoint_port in (("live", port), ("dead", closed)):
            fh.write("[profile %s]\nendpoint_url = http://127.0.0.1:%d\naws_access_key_id = AKIAFAKEFAKEFAKEFAKE\n"
                     "aws_secret_access_key = fakefakefakefakefakefake\n\n" % (name, endpoint_port))
    env = {"AWS_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKEFAKE", "AWS_SECRET_ACCESS_KEY": "fakefakefakefakefakefake",
           "AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": config,
           "AWS_SHARED_CREDENTIALS_FILE": os.path.join(work, "no-credentials")}
    cases = {
        "clean": {"args": ["--profile", "live", "--region", "us-west-2"]},
        "findings": {"args": ["--profile", "live", "--region", "eu-west-1"]},
        "bad_input": {"args": ["--prices", os.path.join(work, "does-not-exist.json")]},
        "unreachable": {"args": ["--profile", "dead", "--region", "us-east-1"]},
    }
    print(json.dumps({"cases": cases, "env": env}), flush=True)
    sys.stdin.read()
finally:
    server.stop()
