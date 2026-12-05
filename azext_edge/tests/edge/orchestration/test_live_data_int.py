# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""Integration coverage for the `az iot ops live-data` command group.

Exercises the full lifecycle against live Azure: enable, show, and disable,
including idempotency on both mutating commands and role-assignment landing at
the selected scope on preview. Stable jobs verify that all three commands are
rejected without changing the instance or runtime configuration.

The lifecycle runs once per outbound identity mode, system-assigned and
user-assigned, because the two differ in which principal the Event Grid role
assignments target and in the ADR namespace outbound identity written, not only
in a config field. Unlike mgmt-actions there is no CLI `execute` equivalent —
per-session data flow is owned by DOE — so the assertions cover the ARM
resources the CLI provisions and the role assignments it grants.

Set azext_edge_live_data_subscriber_object_ids to space-separated, tenant-local
Entra user and group object IDs to exercise direct Subscriber assignments at both
namespace and topic-space scope. Only test-created namespace assignments are
explicitly cleaned up; topic-space assignments follow topic-space deletion.
"""

import os
import subprocess
from typing import Dict, List
from uuid import UUID, uuid4

import pytest
from azure.cli.core import get_default_cli
from knack.log import get_logger

from azext_edge.edge.providers.orchestration.common import (
    EG_TOPICSPACES_PUBLISHER_ROLE_ID,
    EG_TOPICSPACES_SUBSCRIBER_ROLE_ID,
    LIVE_DATA_USER_ROLE_ID,
)
from azext_edge.edge.util.az_client import DEFAULT_EVENTGRID_MGMT_API_VERSION

from ...helpers import assert_role_assignment, run
from ...runtime_checks import read_runtime

logger = get_logger(__name__)


@pytest.mark.livedata
@pytest.mark.serial
@pytest.mark.parametrize("operation", ["enable", "show", "disable"])
def test_live_data_rejects_stable_without_writes(settings, operation):
    if os.environ.get("azext_edge_runtime_channel") != "stable":
        pytest.skip("Stable rejection checks apply only to GA runtimes; preview runs the lifecycle tests.")
    from ...settings import EnvironmentVariables

    for variable in (EnvironmentVariables.instance, EnvironmentVariables.rg):
        settings.add_to_config(variable.value)
    name = settings.env.azext_edge_instance
    group = settings.env.azext_edge_rg
    if not name or not group:
        raise AssertionError("Stable Live Data rejection tests require an instance and resource group.")
    _, instance_before, extensions_before = read_runtime(name, group)
    arguments = ["az", "iot", "ops", "live-data", operation, "-i", name, "-g", group, "--no-progress"]
    if operation == "enable":
        subscription = instance_before["id"].split("/")[2]
        arguments.extend([
            "--eg-resource-id",
            f"/subscriptions/{subscription}/resourceGroups/{group}/providers/Microsoft.EventGrid/namespaces/unused",
            "--skip-ra",
        ])
    elif operation == "disable":
        arguments.append("--yes")
    result = subprocess.run(arguments, capture_output=True, text=True, check=False)
    assert result.returncode != 0, f"Live Data {operation} unexpectedly succeeded on stable."
    cloud = get_default_cli().cloud.name
    rejection = (
        f"the aio preview runtime is not supported in {cloud.lower()}."
        if cloud == "AzureUSGovernment" else "requires a preview runtime; the target uses stable"
    )
    assert rejection in result.stderr.lower(), result.stderr
    assert not result.stdout.strip()
    _, instance_after, extensions_after = read_runtime(name, group)
    assert instance_after["properties"] == instance_before["properties"]
    configuration = ("version", "releaseTrain", "configurationSettings", "autoUpgradeMinorVersion")
    before = {ext["id"]: {key: ext["properties"].get(key) for key in configuration} for ext in extensions_before}
    after = {ext["id"]: {key: ext["properties"].get(key) for key in configuration} for ext in extensions_after}
    assert after == before


def _describe_existing_state(show_result: Dict) -> List[str]:
    """Name every Live Data sub-resource that already exists.

    `show` reports `enabled` as the conjunction of every sub-resource, so a
    partially configured instance reports False. Enabling on top of that and
    disabling afterwards would delete resources the run did not create, so the
    fixture refuses on any trace rather than on `enabled` alone.
    """
    found: List[str] = []

    instance_section = show_result.get("instance") or {}
    for key in ("dataflowProfile", "dataflowEndpoint"):
        if (instance_section.get(key) or {}).get("exists"):
            found.append(f"instance.{key}")

    eg_section = show_result.get("eventGrid")
    if eg_section and (eg_section.get("topicSpace") or {}).get("exists"):
        found.append("eventGrid.topicSpace")

    adr_section = show_result.get("deviceRegistryNamespace") or {}
    if adr_section.get("observabilityEndpoint"):
        found.append("deviceRegistryNamespace.observabilityEndpoint")

    return found


def _assert_sub_resources_exist(show_result: Dict) -> None:
    """Every sub-resource `show` reports should exist once enable has completed."""
    assert show_result["enabled"] is True, f"show reported disabled after enable: {show_result}"

    instance_section = show_result["instance"]
    assert instance_section["dataflowProfile"]["exists"] is True
    assert instance_section["dataflowEndpoint"]["exists"] is True

    eg_section = show_result["eventGrid"]
    assert eg_section is not None, "eventGrid section was null, the observability endpoint was not discoverable"
    assert eg_section["topicSpace"]["exists"] is True

    adr_section = show_result["deviceRegistryNamespace"]
    assert adr_section is not None
    assert adr_section["observabilityEnabled"] is True, "ADR namespace observability is not enabled"
    assert adr_section["observabilityEndpoint"] is not None, "ADR observability endpoint entry missing"
    assert adr_section["observabilityEndpoint"]["address"]


def _list_topic_space_names(eg_resource_id: str) -> List[str]:
    """Every topic space on the namespace, following pagination."""
    url = (
        f"{eg_resource_id}/topicSpaces"
        f"?api-version={DEFAULT_EVENTGRID_MGMT_API_VERSION.value}"
    )
    names: List[str] = []
    while url:
        page = run(f'az rest --method get --url "{url}"')
        names.extend(space["name"] for space in page.get("value", []))
        url = page.get("nextLink")
    return names


def _ensure_eg_namespace(request, settings, resource_group: str, location: str) -> str:
    """Resolve the Event Grid namespace, creating a throwaway when none is supplied."""
    eg_resource_id = settings.env.azext_edge_eg_resource_id
    if eg_resource_id:
        return eg_resource_id

    created_eg_name = f"livedata{uuid4().hex[:10]}"

    def _delete_eg_namespace() -> None:
        try:
            run(f"az eventgrid namespace delete -n {created_eg_name} -g {resource_group} -y")
        except Exception:
            logger.error(f"Failed to delete Event Grid namespace {created_eg_name}.")

    request.addfinalizer(_delete_eg_namespace)
    run("az extension add --upgrade -n eventgrid -y")
    run(
        f"az eventgrid namespace create -n {created_eg_name} -g {resource_group} -l {location} "
        '--topic-spaces-configuration \'{"state":"Enabled"}\' '
        '--sku \'{"name":"Standard","capacity":1}\''
    )
    return run(f"az eventgrid namespace show -n {created_eg_name} -g {resource_group}")["id"]


@pytest.fixture(scope="module")
def user_assigned_mi(request, settings) -> str:
    """A user-assigned managed identity, assigned to the instance for dataflow use.

    Reuses a caller-supplied identity when configured, otherwise creates a
    throwaway. Named with uuid4 rather than the seeded generate_random_string,
    which repeats across runs against the shared test resource group.
    """
    from ...settings import EnvironmentVariables

    settings.add_to_config(EnvironmentVariables.user_assigned_mi_id.value)
    resource_group = settings.env.azext_edge_rg
    instance_name = settings.env.azext_edge_instance

    mi_id = settings.env.azext_edge_user_assigned_mi_id
    if not mi_id:
        mi_name = f"livedata-mi-{uuid4().hex[:8]}"

        def _delete_mi() -> None:
            try:
                run(f"az identity delete -n {mi_name} -g {resource_group}")
            except Exception:
                logger.error(f"Failed to delete managed identity {mi_name}.")

        request.addfinalizer(_delete_mi)
        mi_id = run(f"az identity create -n {mi_name} -g {resource_group}")["id"]

        def _remove_identity() -> None:
            try:
                run(
                    f"az iot ops identity remove -n {instance_name} -g {resource_group} "
                    f'--mi-user-assigned "{mi_id}"'
                )
            except Exception:
                logger.error(f"Failed to remove user-assigned identity {mi_id} from {instance_name}.")

        request.addfinalizer(_remove_identity)

    run(f'az iot ops identity assign -n {instance_name} -g {resource_group} --mi-user-assigned "{mi_id}"')
    return mi_id


@pytest.fixture(scope="module")
def live_data_setup(request, settings):
    """Resolve prerequisites and guarantee a clean baseline for the lifecycle.

    Requires an existing IoT Operations instance backed by an ADR namespace.
    Creates an Event Grid namespace when one is not supplied.
    """
    from ...settings import EnvironmentVariables

    if os.environ.get("azext_edge_runtime_channel") == "stable":
        pytest.skip("The Live Data lifecycle requires a preview runtime.")

    for var in (
        EnvironmentVariables.rg,
        EnvironmentVariables.instance,
        EnvironmentVariables.eg_resource_id,
    ):
        settings.add_to_config(var.value)

    instance_name = settings.env.azext_edge_instance
    resource_group = settings.env.azext_edge_rg
    if not all([instance_name, resource_group]):
        raise AssertionError(
            "Cannot run live-data tests without an instance and resource group. "
            f"Current settings:\n {settings}"
        )

    instance = run(f"az iot ops show -n {instance_name} -g {resource_group}")
    ns_id = instance.get("properties", {}).get("adrNamespaceRef", {}).get("resourceId")
    if not ns_id:
        raise AssertionError(
            f"Instance '{instance_name}' has no ADR namespace reference, which Live Data requires."
        )

    location = run(f'az resource show --ids "{ns_id}"')["location"]

    # A pre-existing enablement cannot be faithfully restored, so refuse rather
    # than run on top of it. `enabled` alone is insufficient, since a half
    # configured instance reports False; refuse on any trace.
    initial_state = run(f"az iot ops live-data show -i {instance_name} -g {resource_group}")
    existing = _describe_existing_state(initial_state)
    if existing:
        raise AssertionError(
            f"Instance '{instance_name}' already has Live Data traces: {existing}. "
            "Refusing to run so the test does not delete resources it did not create."
        )

    eg_resource_id = _ensure_eg_namespace(
        request=request, settings=settings, resource_group=resource_group, location=location
    )
    common = f"-i {instance_name} -g {resource_group}"

    yield {
        "instanceName": instance_name,
        "resourceGroup": resource_group,
        "egResourceId": eg_resource_id,
        "adrNamespaceId": ns_id,
    }

    try:
        run(f"az iot ops live-data disable {common} -y")
    except Exception:
        logger.error("Failed to disable live-data during teardown.")


@pytest.mark.livedata
@pytest.mark.serial
@pytest.mark.parametrize("auth_mode", ["systemAssigned", "userAssigned"])
def test_live_data_lifecycle(request, live_data_setup, auth_mode: str) -> None:
    """enable -> show -> disable, plus idempotency on both mutating commands.

    Runs once per outbound identity mode. A user-assigned identity changes both
    the dataflow endpoint auth block and the ADR namespace outbound identity, and
    which principal receives the Event Grid role assignments.
    """
    instance_name = live_data_setup["instanceName"]
    resource_group = live_data_setup["resourceGroup"]
    eg_resource_id = live_data_setup["egResourceId"]
    common = f"-i {instance_name} -g {resource_group}"

    mi_id = request.getfixturevalue("user_assigned_mi") if auth_mode == "userAssigned" else None
    enable_command = f'az iot ops live-data enable {common} --eg-resource-id "{eg_resource_id}" --yes'
    if mi_id:
        enable_command += f' --mi-user-assigned "{mi_id}"'

    # --- Baseline ---
    before = run(f"az iot ops live-data show {common}")
    assert before["enabled"] is False, "expected a clean baseline, live-data reported enabled"
    namespace_url = f"{eg_resource_id}?api-version={DEFAULT_EVENTGRID_MGMT_API_VERSION.value}"
    namespace_before = run(f'az rest --method get --url "{namespace_url}"')
    topic_spaces_before = namespace_before["properties"]["topicSpacesConfiguration"]
    expected_topic_spaces = {
        **topic_spaces_before,
        "maximumClientSessionsPerAuthenticationName": max(
            topic_spaces_before.get("maximumClientSessionsPerAuthenticationName", 1), 10,
        ),
    }

    def _ensure_disabled() -> None:
        try:
            run(f"az iot ops live-data disable {common} -y")
        except Exception:
            logger.error(f"Failed to disable live-data after the {auth_mode} lifecycle test.")

    request.addfinalizer(_ensure_disabled)

    # --- Enable ---
    enable_result = run(enable_command)
    namespace_after = run(f'az rest --method get --url "{namespace_url}"')
    assert namespace_after["properties"]["topicSpacesConfiguration"] == expected_topic_spaces
    topic_space_name = enable_result["eventGrid"]["topicSpace"]["name"]
    assert topic_space_name
    assert enable_result["instance"]["dataflowProfile"]["name"]
    assert enable_result["instance"]["dataflowEndpoint"]["name"]

    expected_method = "UserAssignedManagedIdentity" if mi_id else "SystemAssignedManagedIdentity"
    endpoint_auth = enable_result["instance"]["dataflowEndpoint"]["authentication"]
    assert endpoint_auth["method"] == expected_method, f"unexpected endpoint auth: {endpoint_auth}"

    expected_outbound = "UserAssigned" if mi_id else "SystemAssigned"
    outbound_identity = enable_result["deviceRegistryNamespace"]["outboundIdentity"]
    assert outbound_identity["type"] == expected_outbound, f"unexpected outbound identity: {outbound_identity}"

    # --- Role assignments landed at Event Grid namespace scope (default) ---
    assert enable_result["roleAssignmentScope"] == "namespace"
    role_assignments = enable_result["roleAssignments"]
    instance_grant = role_assignments["instance"]
    adr_grant = role_assignments["adrNamespace"]
    assert instance_grant["roles"] == [EG_TOPICSPACES_PUBLISHER_ROLE_ID]
    assert adr_grant["roles"] == [EG_TOPICSPACES_SUBSCRIBER_ROLE_ID]
    assert_role_assignment(
        scope=eg_resource_id,
        assignee=instance_grant["principalId"],
        expected_role_ids=instance_grant["roles"],
    )
    assert_role_assignment(
        scope=eg_resource_id,
        assignee=adr_grant["principalId"],
        expected_role_ids=adr_grant["roles"],
    )

    # --- Show reflects reality ---
    _assert_sub_resources_exist(run(f"az iot ops live-data show {common}"))

    # --- Enable is idempotent ---
    run(enable_command)
    _assert_sub_resources_exist(run(f"az iot ops live-data show {common}"))
    namespace_after = run(f'az rest --method get --url "{namespace_url}"')
    assert namespace_after["properties"]["topicSpacesConfiguration"] == expected_topic_spaces

    # --- Disable tears down every sub-resource ---
    run(f"az iot ops live-data disable {common} -y")
    after_disable = run(f"az iot ops live-data show {common}")
    assert after_disable["enabled"] is False
    assert after_disable["instance"]["dataflowProfile"]["exists"] is False
    assert after_disable["instance"]["dataflowEndpoint"]["exists"] is False

    # show discovers Event Grid through the ADR observability endpoint, so removing that
    # entry takes the whole eventGrid section with it. Assert the endpoint is gone, then
    # check the Event Grid side directly since show can no longer reach it.
    assert after_disable["deviceRegistryNamespace"]["observabilityEndpoint"] is None
    assert after_disable["eventGrid"] is None
    assert topic_space_name not in _list_topic_space_names(eg_resource_id)
    namespace_after = run(f'az rest --method get --url "{namespace_url}"')
    assert namespace_after["properties"]["topicSpacesConfiguration"] == expected_topic_spaces

    # --- Disable is idempotent ---
    run(f"az iot ops live-data disable {common} -y")


@pytest.mark.livedata
@pytest.mark.serial
def test_live_data_ra_scope_topic_space(request, live_data_setup) -> None:
    """--ra-scope topic-space grants roles at the topic-space resource and removes them on disable."""
    instance_name = live_data_setup["instanceName"]
    resource_group = live_data_setup["resourceGroup"]
    eg_resource_id = live_data_setup["egResourceId"]
    common = f"-i {instance_name} -g {resource_group}"

    before = run(f"az iot ops live-data show {common}")
    assert before["enabled"] is False, "expected a clean baseline, live-data reported enabled"

    def _ensure_disabled() -> None:
        try:
            run(f"az iot ops live-data disable {common} -y")
        except Exception:
            logger.error("Failed to disable live-data after the topic-space scope test.")

    request.addfinalizer(_ensure_disabled)

    enable_result = run(
        f'az iot ops live-data enable {common} --eg-resource-id "{eg_resource_id}" --ra-scope topic-space --yes'
    )
    assert enable_result["roleAssignmentScope"] == "topic-space"
    topic_space_name = enable_result["eventGrid"]["topicSpace"]["name"]
    ts_scope = f"{eg_resource_id}/topicSpaces/{topic_space_name}"

    role_assignments = enable_result["roleAssignments"]
    for key in ("instance", "adrNamespace"):
        grant = role_assignments[key]
        assert grant["principalId"], f"{key} has no principal after enable"
        assert_role_assignment(
            scope=ts_scope,
            assignee=grant["principalId"],
            expected_role_ids=grant["roles"],
        )

    # Disable removes the topic space, which takes the topic-space-scoped role
    # assignments with it — nothing left orphaned.
    run(f"az iot ops live-data disable {common} -y")
    assert topic_space_name not in _list_topic_space_names(eg_resource_id)


@pytest.mark.livedata
@pytest.mark.serial
def test_live_data_user_reader_assignment(request, live_data_setup, settings) -> None:
    """Direct user Reader assignment is idempotent and preserved on disable."""
    from ...settings import EnvironmentVariables

    settings.add_to_config(EnvironmentVariables.live_data_user_object_id.value)
    user_object_id = settings.env.azext_edge_live_data_user_object_id
    if not user_object_id:
        pytest.skip(
            "Set azext_edge_live_data_user_object_id to an Entra user object ID "
            "from the resource tenant to test direct user assignment."
        )

    instance_name = live_data_setup["instanceName"]
    resource_group = live_data_setup["resourceGroup"]
    eg_resource_id = live_data_setup["egResourceId"]
    adr_namespace_id = live_data_setup["adrNamespaceId"]
    common = f"-i {instance_name} -g {resource_group}"
    enable_command = (
        f'az iot ops live-data enable {common} --eg-resource-id "{eg_resource_id}" '
        f'--adr-reader-object-ids "{user_object_id}" --yes'
    )
    cleanup = {"assignmentId": "", "created": False}

    def _cleanup() -> None:
        try:
            run(f"az iot ops live-data disable {common} -y")
        except Exception:
            logger.error("Failed to disable live-data after the user assignment test.")
        if cleanup["created"] and cleanup["assignmentId"]:
            try:
                run(f'az role assignment delete --ids "{cleanup["assignmentId"]}"')
            except Exception:
                logger.error(
                    f"Failed to remove test-created role assignment {cleanup['assignmentId']}."
                )

    request.addfinalizer(_cleanup)

    first_result = run(enable_command)
    first_users = first_result["roleAssignments"]["users"]
    first_assignment = first_users["assignments"][0]
    cleanup.update(
        assignmentId=first_assignment["assignmentId"],
        created=first_assignment["created"],
    )
    assert first_users["roleId"] == LIVE_DATA_USER_ROLE_ID
    assert first_users["scope"].lower() == adr_namespace_id.lower()
    assert first_users["preservedOnDisable"] is True
    assert len(first_users["assignments"]) == 1
    assert first_assignment["principalId"] == user_object_id.lower()
    assert first_assignment["assignmentId"]
    expected_reader = {
        "principalId": first_assignment["principalId"],
        "assignmentId": first_assignment["assignmentId"],
    }
    shown = run(f"az iot ops live-data show {common}")
    assert expected_reader in shown["deviceRegistryNamespace"]["userReaderAssignments"]
    assert_role_assignment(
        scope=adr_namespace_id,
        assignee=user_object_id,
        expected_role_ids=LIVE_DATA_USER_ROLE_ID,
    )

    second_result = run(enable_command)
    second_assignment = second_result["roleAssignments"]["users"]["assignments"][0]
    assert second_assignment["assignmentId"].lower() == first_assignment["assignmentId"].lower()
    assert second_assignment["created"] is False

    run(f"az iot ops live-data disable {common} -y")
    shown = run(f"az iot ops live-data show {common}")
    assert shown["enabled"] is False
    assert expected_reader in shown["deviceRegistryNamespace"]["userReaderAssignments"]
    assert_role_assignment(
        scope=adr_namespace_id,
        assignee=user_object_id,
        expected_role_ids=LIVE_DATA_USER_ROLE_ID,
    )


@pytest.mark.livedata
@pytest.mark.serial
@pytest.mark.parametrize("ra_scope", ["namespace", "topic-space"])
def test_live_data_subscriber_assignments(request, live_data_setup, settings, ra_scope) -> None:
    """Explicit subscribers are additive, idempotent, and follow the selected scope."""
    from ...settings import EnvironmentVariables

    object_ids = settings.add_to_config(
        EnvironmentVariables.live_data_subscriber_object_ids.value, conversion=str.split,
    )
    if not object_ids:
        pytest.skip(
            "Set azext_edge_live_data_subscriber_object_ids to space-separated Entra user/group object IDs "
            "from the resource tenant to test direct subscriber assignments."
        )
    object_ids = list(dict.fromkeys(str(UUID(value)) for value in object_ids))
    instance_name = live_data_setup["instanceName"]
    resource_group = live_data_setup["resourceGroup"]
    common = f"-i {instance_name} -g {resource_group}"
    enable_command = [
        "az", "iot", "ops", "live-data", "enable", "-i", instance_name, "-g", resource_group,
        "--eg-resource-id", live_data_setup["egResourceId"], "--ra-scope", ra_scope, "--no-progress", "--yes",
    ]
    created_assignments = []

    def _cleanup() -> None:
        try:
            run(f"az iot ops live-data disable {common} -y")
        except Exception:
            logger.error("Failed to disable live-data after the subscriber assignment test.")
        if ra_scope == "namespace":
            for assignment_id in created_assignments:
                try:
                    run(["az", "role", "assignment", "delete", "--ids", assignment_id], shell_mode=False)
                except Exception:
                    logger.error(f"Failed to remove test-created role assignment {assignment_id}.")

    request.addfinalizer(_cleanup)

    first = run(enable_command + ["--eg-subscriber-object-ids", *object_ids], shell_mode=False)
    subscribers = first["roleAssignments"]["subscribers"]
    created_assignments.extend(
        assignment["assignmentId"] for assignment in subscribers["assignments"] if assignment["created"]
    )
    expected_scope = live_data_setup["egResourceId"]
    if ra_scope == "topic-space":
        expected_scope += f'/topicSpaces/{first["eventGrid"]["topicSpace"]["name"]}'
    assert subscribers["scope"].lower() == expected_scope.lower()
    assert subscribers["roleId"] == EG_TOPICSPACES_SUBSCRIBER_ROLE_ID
    assert subscribers["preservedOnDisable"] == (ra_scope == "namespace")
    assert [assignment["principalId"] for assignment in subscribers["assignments"]] == object_ids
    for object_id in object_ids:
        assert_role_assignment(expected_scope, object_id, EG_TOPICSPACES_SUBSCRIBER_ROLE_ID)

    shown = run(f"az iot ops live-data show {common}")
    scope_section = "namespace" if ra_scope == "namespace" else "topicSpace"
    shown_assignments = shown["eventGrid"][scope_section]["subscriberAssignments"]
    for assignment in subscribers["assignments"]:
        assert any(
            item["principalId"].lower() == assignment["principalId"].lower()
            and item["assignmentId"].lower() == assignment["assignmentId"].lower()
            for item in shown_assignments
        )

    second = run(enable_command + ["--eg-subscriber-object-ids", *object_ids], shell_mode=False)
    assert second["roleAssignments"]["subscribers"]["assignments"] == [
        {**assignment, "created": False} for assignment in subscribers["assignments"]
    ]
    run(enable_command, shell_mode=False)
    for object_id in object_ids:
        assert_role_assignment(expected_scope, object_id, EG_TOPICSPACES_SUBSCRIBER_ROLE_ID)

    run(f"az iot ops live-data disable {common} -y")
    if ra_scope == "namespace":
        for object_id in object_ids:
            assert_role_assignment(expected_scope, object_id, EG_TOPICSPACES_SUBSCRIBER_ROLE_ID)
