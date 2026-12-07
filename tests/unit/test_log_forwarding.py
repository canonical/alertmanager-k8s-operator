# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Feature: the charm forwards its logs to a related loki, and copes when that relation goes."""

import dataclasses
import json
from typing import Iterator
from unittest.mock import patch

import pytest
from ops.model import ActiveStatus, MaintenanceStatus
from ops.testing import Context, Exec, Mount, Relation, State


@pytest.fixture(autouse=True)
def redirect_charm_container_ca_dir(tmp_path):
    """Keep the charm from writing the received CAs to the real filesystem, as in test_receive_ca_cert.py."""
    with patch(
        "src.charm.AlertmanagerCharm._recv_ca_cert_folder_path",
        str(tmp_path / "juju_receive-ca-cert"),
    ):
        yield


@pytest.fixture
def logging_relation() -> Relation:
    return Relation("logging", remote_app_name="loki")


def test_charm_is_active_with_a_logging_relation(
    context: Context, base_state: State, logging_relation
):
    # GIVEN a charm related to loki
    state_in = dataclasses.replace(base_state, relations=[*base_state.relations, logging_relation])

    # WHEN the charm reconciles
    state = context.run(context.on.config_changed(), state_in)

    # THEN the charm is active
    assert isinstance(state.unit_status, ActiveStatus)


def test_charm_handles_a_departing_loki_unit_without_erroring(
    context: Context, base_state: State, logging_relation
):
    # GIVEN a charm related to loki
    state_in = dataclasses.replace(base_state, relations=[*base_state.relations, logging_relation])

    # WHEN loki's unit departs
    # THEN the charm does not raise
    context.run(context.on.relation_departed(logging_relation, remote_unit=0), state_in)


def test_charm_is_active_after_the_logging_relation_is_removed(
    context: Context, base_state: State, logging_relation
):
    # GIVEN a charm that was related to loki
    state_in = dataclasses.replace(base_state, relations=[*base_state.relations, logging_relation])
    state = context.run(context.on.relation_broken(logging_relation), state_in)

    # WHEN the relation is gone and the charm reconciles
    state = dataclasses.replace(
        state, relations=[r for r in state.relations if r.id != logging_relation.id]
    )
    state = context.run(context.on.update_status(), state)

    # THEN the charm is active
    assert isinstance(state.unit_status, ActiveStatus)


HTTP_URL = "http://loki-0:3100/loki/api/v1/push"
HTTPS_URL = "https://loki-0:3100/loki/api/v1/push"
CA = "-----BEGIN CERTIFICATE-----\n ... CA ... \n-----END CERTIFICATE-----"


def _logging_relation_with_url(url: str) -> Relation:
    return Relation(
        "logging",
        remote_app_name="loki",
        remote_units_data={0: {"endpoint": json.dumps({"url": url})}},
    )


def _receive_ca_cert_relation() -> Relation:
    return Relation("receive-ca-cert", remote_app_data={"certificates": json.dumps([CA])})


def _with_relations(state: State, *relations: Relation) -> State:
    """`state` with its relations replaced, by endpoint, by the given ones."""
    endpoints = {r.endpoint for r in relations}
    kept = [r for r in state.relations if r.endpoint not in endpoints]
    return dataclasses.replace(state, relations=[*kept, *relations])


@pytest.fixture
def trusting_state(base_state: State, tmp_path) -> State:
    """`base_state`, whose workload already has a received CA, as an earlier hook would leave it.

    `ops.testing` wipes the workload filesystem before each run, so the CA folder is mounted.
    """
    ca_dir = tmp_path / "workload-ca"
    ca_dir.mkdir()
    (ca_dir / "0.crt").write_text(CA)
    container = base_state.get_container("alertmanager")
    mount = Mount(location=str(tmp_path / "juju_receive-ca-cert"), source=ca_dir)
    return dataclasses.replace(
        base_state,
        containers=[dataclasses.replace(container, mounts={"received-ca": mount})],
    )


def _log_targets(state: State) -> dict:
    return state.get_container("alertmanager").plan.to_dict().get("log-targets", {})


def _enabled_locations(state: State) -> set:
    return {t["location"] for t in _log_targets(state).values() if t["services"] == ["all"]}


def test_a_loki_url_change_forwards_through_a_new_log_target(
    context: Context, trusting_state: State
):
    """Pebble keeps sending to a log target's first URL, so a changed URL needs a new target."""
    # GIVEN the workload trusts a CA, and logs are forwarded to a plain-http loki
    http_relation = _logging_relation_with_url(HTTP_URL)
    state = context.run(
        context.on.relation_changed(http_relation), _with_relations(trusting_state, http_relation)
    )
    (http_target,) = _log_targets(state)

    # WHEN the same loki unit moves to https
    https_relation = _logging_relation_with_url(HTTPS_URL)
    state = context.run(
        context.on.relation_changed(https_relation), _with_relations(state, https_relation)
    )

    # THEN the https url is forwarded to under a different target name than the http one,
    targets = _log_targets(state)
    (https_target,) = (name for name, t in targets.items() if t["location"] == HTTPS_URL)
    assert https_target != http_target
    assert targets[https_target]["services"] == ["all"]
    # AND the stale target no longer forwards anything
    assert targets[http_target]["services"] == ["-all"]


def test_an_unchanged_loki_url_keeps_its_log_target(context: Context, base_state: State):
    # GIVEN logs are forwarded to a plain-http loki
    relation = _logging_relation_with_url(HTTP_URL)
    state = context.run(
        context.on.relation_changed(relation), _with_relations(base_state, relation)
    )
    targets = _log_targets(state)

    # WHEN the charm reconciles again with the same url
    state = context.run(context.on.update_status(), state)

    # THEN the log target is the same one, still forwarding
    assert _log_targets(state) == targets
    assert _enabled_locations(state) == {HTTP_URL}


def test_https_loki_is_not_forwarded_to_until_the_expected_ca_arrives(
    context: Context, base_state: State
):
    """Pebble caches its CA pool at its first https request, so it must not make one too early."""
    # GIVEN the charm is related to a CA provider that has not sent its CA yet
    ca = Relation("receive-ca-cert")
    state = _with_relations(base_state, ca)

    # WHEN loki is related over https
    relation = _logging_relation_with_url(HTTPS_URL)
    state = context.run(
        context.on.relation_changed(relation), _with_relations(state, relation)
    )

    # THEN nothing is forwarded to loki
    assert _enabled_locations(state) == set()

    # WHEN the CA arrives
    ca = _receive_ca_cert_relation()
    state = context.run(context.on.relation_changed(ca), _with_relations(state, ca))

    # THEN logs are forwarded to loki over https
    assert _enabled_locations(state) == {HTTPS_URL}


def test_https_loki_is_forwarded_to_at_once_when_no_ca_is_expected(
    context: Context, base_state: State
):
    """A loki with a public CA needs no CA from a relation, so there is nothing to wait for."""
    # GIVEN the charm has no CA relation
    relation = _logging_relation_with_url(HTTPS_URL)

    # WHEN loki is related over https
    state = context.run(
        context.on.relation_changed(relation), _with_relations(base_state, relation)
    )

    # THEN logs are forwarded to it
    assert _enabled_locations(state) == {HTTPS_URL}


def test_plain_http_loki_is_forwarded_to_without_a_ca(context: Context, base_state: State):
    # GIVEN the workload has no CA
    relation = _logging_relation_with_url(HTTP_URL)

    # WHEN a plain-http loki is related
    state = context.run(
        context.on.relation_changed(relation), _with_relations(base_state, relation)
    )

    # THEN logs are forwarded to it
    assert _enabled_locations(state) == {HTTP_URL}


KILL_PEBBLE = ["sh", "-c", "kill -TERM 1"]
OTHER_CA = "-----BEGIN CERTIFICATE-----\n ... OTHER CA ... \n-----END CERTIFICATE-----"


@pytest.fixture
def lasting_workload_state(base_state: State, tmp_path) -> Iterator[State]:
    """`base_state`, whose workload keeps Pebble's marker from run to run.

    `ops.testing` wipes the workload filesystem before each run, so the marker's folder is mounted.
    This workload can also be told to kill Pebble.
    """
    marker_dir = tmp_path / "workload-marker"
    marker_dir.mkdir()
    mount_at = tmp_path / "pebble-marker"
    container = base_state.get_container("alertmanager")
    container = dataclasses.replace(
        container,
        mounts={"marker": Mount(location=str(mount_at), source=marker_dir)},
        execs={*container.execs, Exec(KILL_PEBBLE)},
    )
    with patch("src.charm.AlertmanagerCharm._trust_marker_path", str(mount_at / "trust-sha")):
        yield dataclasses.replace(base_state, containers=[container])


def _pebble_was_killed(context: Context) -> bool:
    return any(args.command == KILL_PEBBLE for args in context.exec_history["alertmanager"])


def test_pebble_is_restarted_when_the_ca_changes_after_it_forwarded_over_https(
    context: Context, lasting_workload_state: State
):
    """Pebble caches its CA pool at its first https request, so only a restart can refresh it."""
    # GIVEN logs are forwarded over https, verified against a received CA
    loki, ca = _logging_relation_with_url(HTTPS_URL), _receive_ca_cert_relation()
    state = _with_relations(lasting_workload_state, loki, ca)
    state = context.run(context.on.relation_changed(ca), state)
    assert _enabled_locations(state) == {HTTPS_URL}
    assert not _pebble_was_killed(context)

    # WHEN the CA is replaced
    ca = dataclasses.replace(ca, remote_app_data={"certificates": json.dumps([OTHER_CA])})
    state = context.run(context.on.relation_changed(ca), _with_relations(state, ca))

    # THEN the charm restarts Pebble, and waits for it to come back
    assert _pebble_was_killed(context)
    assert isinstance(state.unit_status, MaintenanceStatus)


def test_pebble_is_not_restarted_when_the_ca_is_unchanged(
    context: Context, lasting_workload_state: State
):
    # GIVEN logs are forwarded over https
    loki, ca = _logging_relation_with_url(HTTPS_URL), _receive_ca_cert_relation()
    state = _with_relations(lasting_workload_state, loki, ca)
    state = context.run(context.on.relation_changed(ca), state)

    # WHEN the CA relation changes without changing the CA
    state = context.run(context.on.relation_changed(ca), state)

    # THEN Pebble is left alone
    assert not _pebble_was_killed(context)
    assert isinstance(state.unit_status, ActiveStatus)


def test_pebble_is_not_restarted_when_the_same_cas_are_numbered_in_another_order(
    context: Context, lasting_workload_state: State
):
    """The charm numbers the received CAs from an unordered set, so their file names can swap."""
    # GIVEN logs are forwarded over https, verified against two received CAs
    loki, ca = _logging_relation_with_url(HTTPS_URL), _receive_ca_cert_relation()
    state = _with_relations(lasting_workload_state, loki, ca)
    getter = "src.charm.CertificateTransferRequires.get_all_certificates"
    with patch(getter, return_value=[CA, OTHER_CA]):
        state = context.run(context.on.relation_changed(ca), state)
    assert _enabled_locations(state) == {HTTPS_URL}

    # WHEN the same CAs come back in the other order
    with patch(getter, return_value=[OTHER_CA, CA]):
        state = context.run(context.on.relation_changed(ca), state)

    # THEN Pebble is left alone
    assert not _pebble_was_killed(context)
    assert isinstance(state.unit_status, ActiveStatus)


def test_pebble_is_not_restarted_when_the_ca_changes_but_logs_go_over_http(
    context: Context, lasting_workload_state: State
):
    # GIVEN logs are forwarded over plain http, and a CA is installed
    loki, ca = _logging_relation_with_url(HTTP_URL), _receive_ca_cert_relation()
    state = _with_relations(lasting_workload_state, loki, ca)
    state = context.run(context.on.relation_changed(ca), state)

    # WHEN the CA is replaced
    ca = dataclasses.replace(ca, remote_app_data={"certificates": json.dumps([OTHER_CA])})
    context.run(context.on.relation_changed(ca), _with_relations(state, ca))

    # THEN Pebble never cached a pool that mattered, so it is left alone
    assert not _pebble_was_killed(context)
