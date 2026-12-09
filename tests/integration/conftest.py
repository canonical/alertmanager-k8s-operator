#!/usr/bin/env python3
# Copyright 2021 Canonical Ltd.
# See LICENSE file for licensing details.

import os
import socket
import subprocess
from pathlib import Path

import pytest
from helpers import AM_APP

# Step definitions shared by the feature files, grouped by topic.
pytest_plugins = [
    "steps.alerting",
    "steps.clients",
    "steps.deployment",
    "steps.grafana",
    "steps.log_forwarding_tls",
    "steps.relations",
    "steps.telemetry",
    "steps.tls",
]

PYTEST_HTTP_SERVER_PORT = 8000


@pytest.fixture(scope="session")
def httpserver_listen_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0)
    try:
        # IP address does not need to be reachable; we just want the local outbound interface.
        s.connect(("8.8.8.8", 1))
        local_ip_address = s.getsockname()[0]
    except Exception:
        local_ip_address = "127.0.0.1"
    finally:
        s.close()
    return local_ip_address, PYTEST_HTTP_SERVER_PORT


@pytest.fixture
def app() -> str:
    """The alertmanager application a scenario talks about.

    Steps take the application from this fixture rather than from `AM_APP`, so that a
    scenario that needs an application of its own (one serving over HTTPS, or one
    deployed from Charmhub to be refreshed) can switch every later step to it, through
    the `target_fixture` of the step that deploys it.
    """
    return AM_APP


@pytest.fixture(scope="session")
def charm_path() -> Path:
    """Return the absolute path to the built charm.

    Reads CHARM_PATH from the environment when set (standard on CI).  Falls
    back to locating any pre-built ``*.charm`` file in the repository root,
    and finally builds one with ``charmcraft pack`` if none is found.

    Returns an absolute path so that ``juju deploy`` unambiguously treats it
    as a local charm (filenames containing ``@`` are otherwise ambiguous).
    """
    if charm_file := os.environ.get("CHARM_PATH"):
        return Path(charm_file).resolve()

    existing = sorted(Path(".").glob("*.charm"))
    if existing:
        return existing[-1].resolve()

    subprocess.run(["charmcraft", "pack"], check=True)
    return sorted(Path(".").glob("*.charm"))[-1].resolve()
