# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Feature: Pebble is restarted when the workload CAs change after it forwarded logs over https.

Pebble loads the system CAs at its first https request and never reloads them. The log
forwarding library tells whether the CAs changed; the charm restarts Pebble when it says so.
"""

import dataclasses
from unittest.mock import patch

import ops
import pytest
from ops.testing import Container, Exec

KILL = ["sh", "-c", "kill -TERM 1"]


def _with_log_target(container: Container, location: str, services=("all",)) -> Container:
    layer = ops.pebble.Layer(
        {
            "log-targets": {
                "loki/0": {
                    "override": "replace",
                    "services": list(services),
                    "type": "loki",
                    "location": location,
                }
            }
        }
    )
    return dataclasses.replace(
        container,
        layers={"alertmanager-log-forwarding": layer},
        execs=container.execs | {Exec(KILL)},
    )


def _killed(context) -> bool:
    return any(list(e.command) == KILL for e in context.exec_history["alertmanager"])


@pytest.mark.parametrize(
    "location, fingerprints, event, restarted",
    [
        # CA rotated while https is in use
        ("https://loki-0:3100/loki/api/v1/push", ["old", "new"], "config_changed", True),
        # CA unchanged
        ("https://loki-0:3100/loki/api/v1/push", ["same", "same"], "config_changed", False),
        # CA changed before any https request: Pebble has no stale pool
        ("http://loki-0:3100/loki/api/v1/push", ["old", "new"], "config_changed", False),
        # Pebble has just started: it has not loaded its CAs yet
        ("https://loki-0:3100/loki/api/v1/push", ["old", "new"], "pebble_ready", False),
    ],
)
def test_pebble_is_restarted_only_when_its_ca_pool_is_stale(
    context, base_state, location, fingerprints, event, restarted
):
    # GIVEN a log target to Loki and a workload CA bundle that changes when the CAs are updated
    container = _with_log_target(base_state.get_container("alertmanager"), location)
    state_in = dataclasses.replace(base_state, containers=[container])

    # WHEN the charm updates the CAs
    with patch("charms.loki_k8s.v1.loki_push_api._ca_fingerprint", side_effect=fingerprints):
        if event == "pebble_ready":
            context.run(context.on.pebble_ready(container), state_in)
        else:
            context.run(context.on.config_changed(), state_in)

    # THEN Pebble is restarted only if it may hold a stale pool
    assert _killed(context) is restarted
