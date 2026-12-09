# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Steps about alertmanager forwarding its logs over TLS to a collector.

The collector stands in for Loki: its debug exporter prints every log record it receives,
so that the steps can see what reached it without querying a backend. A collector without
a logging relation is `blocked`, so these steps wait on the applications they use rather
than on every application in the model, as the steps of `steps.relations` do.
"""

import itertools
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict
from urllib.parse import urlparse

import jubilant
import pytest
import yaml
from helpers import model_namespace
from pytest_bdd import given, parsers, then, when
from tenacity import retry, stop_after_delay, wait_fixed

from steps.deployment import deploy_alertmanager, wait_for_active
from steps.relations import COUNTERPARTS, related_apps

COLLECTOR_APP = "collector"
CA_APP = COUNTERPARTS["a CA"].app
PEBBLE = "/charm/bin/pebble"
WORKLOAD_CONTAINER = "alertmanager"

# Each scenario forwards logs from an alertmanager of its own, so that none starts from what
# an earlier one left behind. Juju rejects an application name whose last hyphen-separated
# part is only digits.
_forwarding_apps = (f"alertmanager-fwd{n}" for n in itertools.count())
_config_values = itertools.count()

# Logs trail the events that produce them, and a CA takes a few hooks to reach the workload.
_eventually = retry(wait=wait_fixed(10), stop=stop_after_delay(300), reraise=True)
# A log line trails the service restart that produces it by a few seconds.
_shortly = retry(wait=wait_fixed(2), stop=stop_after_delay(30), reraise=True)


@pytest.fixture
def restarts_before() -> Dict[str, int]:
    """The restart count of each alertmanager workload, as of the step that counted it."""
    return {}


def _kubectl(juju: jubilant.Juju, *args: str) -> str:
    command = ["kubectl", *args, f"--namespace={model_namespace(juju)}"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@given("a collector serving TLS from a CA")
@when("the collector serves TLS again")
def collector_serves_tls(juju: jubilant.Juju):
    apps = juju.status().apps
    if CA_APP not in apps:
        COUNTERPARTS["a CA"].deploy(juju, CA_APP)
    if COLLECTOR_APP not in apps:
        juju.deploy(
            "opentelemetry-collector-k8s",
            COLLECTOR_APP,
            trust=True,
            config={"debug_exporter_for_logs": True},
        )
    if CA_APP not in related_apps(juju, COLLECTOR_APP, "receive-server-cert"):
        juju.integrate(f"{COLLECTOR_APP}:receive-server-cert", f"{CA_APP}:certificates")
    wait_for_active(juju, CA_APP)
    juju.wait(
        lambda status: jubilant.all_agents_idle(status, COLLECTOR_APP),
        timeout=600,
        delay=10,
        successes=3,
    )


@when("the collector stops serving TLS")
def collector_stops_serving_tls(juju: jubilant.Juju):
    juju.remove_relation(f"{COLLECTOR_APP}:receive-server-cert", f"{CA_APP}:certificates")


@given("the collector stopped serving TLS")
def collector_stopped_serving_tls(juju: jubilant.Juju, app: str):
    """Stop it, and wait until alertmanager has switched its target to http."""
    collector_stops_serving_tls(juju)
    alertmanager_forwards_over(juju, app, "http")


@given("the CA rotates its key")
@when("the CA rotates its key")
def ca_rotates_its_key(juju: jubilant.Juju):
    juju.run(f"{CA_APP}/0", "rotate-private-key")
    wait_for_active(juju, CA_APP)


@given("a new alertmanager", target_fixture="app")
def new_alertmanager(juju: jubilant.Juju, charm_path: Path) -> str:
    app = next(_forwarding_apps)
    deploy_alertmanager(juju, charm_path, app)
    return app


@given("alertmanager is forwarding its logs over https")
def alertmanager_is_forwarding_over_https(juju: jubilant.Juju, app: str):
    alertmanager_receives_the_ca(juju, app)
    alertmanager_forwards_logs(juju, app)
    collector_receives_logs_over(juju, app, "https")


@given("alertmanager forwards its logs to the collector")
@when("alertmanager forwards its logs to the collector")
def alertmanager_forwards_logs(juju: jubilant.Juju, app: str):
    juju.integrate(f"{app}:logging", f"{COLLECTOR_APP}:receive-loki-logs")
    wait_for_active(juju, app)


@given("alertmanager receives the CA")
@when("alertmanager receives the CA")
def alertmanager_receives_the_ca(juju: jubilant.Juju, app: str):
    juju.integrate(f"{app}:receive-ca-cert", f"{CA_APP}:send-ca-cert")
    wait_for_active(juju, app)


@when(parsers.parse("alertmanager's configuration is changed {times:d} times"))
def configuration_is_changed(
    juju: jubilant.Juju, app: str, times: int, restarts_before: Dict[str, int]
):
    # Count once the workload is back from any restart the previous steps caused.
    wait_for_active(juju, app)
    collector_receives_logs(juju, app)
    restarts_before[app] = _restart_count(juju, app)
    for _ in range(times):
        # The external URL is only used by the workload, so it is a change unrelated to TLS.
        juju.config(app, {"web_external_url": f"http://{app}-{next(_config_values)}.example:9093"})
        wait_for_active(juju, app)


@_eventually
def alertmanager_forwards_over(juju: jubilant.Juju, app: str, scheme: str):
    plan = yaml.safe_load(juju.ssh(f"{app}/0", f"{PEBBLE} plan", container=WORKLOAD_CONTAINER))
    # A target that is no longer in use stays in the plan, disabled, under the address it had.
    enabled = {
        urlparse(target["location"]).scheme
        for target in (plan.get("log-targets") or {}).values()
        if "all" in target.get("services", [])
    }
    assert enabled == {scheme}, f"alertmanager forwards its logs over {enabled or 'nothing'}"


@_shortly
def _collector_received_startup_line(juju: jubilant.Juju, app: str, since: datetime):
    logs = _kubectl(
        juju,
        "logs",
        f"{COLLECTOR_APP}-0",
        "--container=otelcol",
        f"--since-time={since.strftime('%Y-%m-%dT%H:%M:%SZ')}",
    )
    assert any(
        f"juju_unit={app}/0" in line and "Starting Alertmanager" in line
        for line in logs.splitlines()
    ), f"the collector received no log line from {app}/0 since {since:%H:%M:%S}"


@_eventually
def collector_receives_logs(juju: jubilant.Juju, app: str):
    """Make alertmanager's service log its start-up, and see the collector print it.

    Only the lines since the restart count, so that a line sent by an earlier attempt, to an
    address that has since changed, does not pass for one sent now.
    """
    since = datetime.now(timezone.utc)
    juju.ssh(f"{app}/0", f"{PEBBLE} restart alertmanager", container=WORKLOAD_CONTAINER)
    _collector_received_startup_line(juju, app, since)


@then(parsers.parse("the collector receives alertmanager's logs over {scheme}"))
def collector_receives_logs_over(juju: jubilant.Juju, app: str, scheme: str):
    alertmanager_forwards_over(juju, app, scheme)
    collector_receives_logs(juju, app)


def _restart_count(juju: jubilant.Juju, app: str) -> int:
    selector = f'{{.status.containerStatuses[?(@.name=="{WORKLOAD_CONTAINER}")].restartCount}}'
    return int(_kubectl(juju, "get", "pod", f"{app}-0", f"--output=jsonpath={selector}"))


@then("alertmanager's workload has not restarted because of the changes")
def workload_has_not_restarted_because_of_the_changes(
    juju: jubilant.Juju, app: str, restarts_before: Dict[str, int]
):
    assert _restart_count(juju, app) == restarts_before[app]


@then("alertmanager's workload does not keep restarting")
def workload_does_not_keep_restarting(juju: jubilant.Juju, app: str):
    # A restart per change of the CAs is expected (at most 2 here); a loop of restarts is not.
    assert _restart_count(juju, app) <= 2
