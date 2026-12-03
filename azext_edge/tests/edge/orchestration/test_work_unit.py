# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------


import ast
import json
import re
import shutil
import subprocess
import sys
from copy import deepcopy
from enum import Enum
from random import randint
from typing import (
    Callable,
    Dict,
    FrozenSet,
    List,
    NamedTuple,
    Optional,
    Tuple,
    Type,
    Union,
)
from unittest.mock import Mock

import pytest
import requests
import responses
from azure.core.exceptions import HttpResponseError
from azure.cli.core.azclierror import (
    AzureResponseError,
    InvalidArgumentValueError,
    ValidationError,
)

from azext_edge.edge.common import (
    DEFAULT_ARTIFACT_REGISTRY,
    DEFAULT_BROKER,
    DEFAULT_BROKER_AUTHN,
    DEFAULT_BROKER_LISTENER,
    DEFAULT_DATAFLOW_ENDPOINT,
    DEFAULT_DATAFLOW_PROFILE,
)
from azext_edge.edge.providers.base import DEFAULT_NAMESPACE
from azext_edge.edge.providers.orchestration.common import (
    ARM_ENDPOINT,
    AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
    DEFAULT_HEALTH_CHECKS_INTERVAL,
    EXTENSION_MONIKER_OPS,
    EXTENSION_TYPE_CM,
    EXTENSION_TYPE_OPS,
    EXTENSION_TYPE_SSC,
    OPS_EXTENSION_DEPS,
)
from azext_edge.edge.providers.orchestration.permissions import ROLE_DEF_FORMAT_STR
from azext_edge.edge.providers.orchestration.runtime_catalog import get_runtime_catalog
from azext_edge.edge.providers.orchestration.rp_namespace import (
    HEALTH_PROVIDER,
    RP_NAMESPACE_OPTIONAL_SET,
    RP_NAMESPACE_SET,
)
from azext_edge.edge.providers.orchestration.resources.connector_templates import ConnectorTemplates
from azext_edge.edge.providers.orchestration.targets import (
    InitTargets,
    InstancePhase,
    get_default_cl_name,
)
from azext_edge.edge.providers.orchestration.work import (
    PROVISIONING_STATE_SUCCESS,
    ClusterConnectStatus,
    WorkManager,
    WorkStepKey,
)
from azext_edge.edge.util import assemble_nargs_to_dict
from azext_edge.edge.util.az_client import DEFAULT_DEVICEREGISTRY_MGMT_API_VERSION, OperationTimeoutError

from ...generators import (
    generate_random_string,
    generate_resource_id,
    get_zeroed_subscription,
)
from .resources.conftest import RequestKPIs, get_request_kpis
from .test_template_unit import EXPECTED_EXTENSION_RESOURCE_KEYS, EXPECTED_INSTANCE_RESOURCE_KEYS

ZEROED_SUBSCRIPTION = get_zeroed_subscription()


@pytest.fixture
def deployment_wait_manager(mocked_cmd):
    manager = WorkManager(mocked_cmd)
    manager._targets = Mock(resource_group_name="rg")
    return manager


@pytest.mark.parametrize("error", [None, HttpResponseError(message="Deployment failed")])
def test_wait_for_deployment_terminal_result(mocker, deployment_wait_manager, error):
    poller = Mock()
    poller.done.return_value = True
    poller.result.side_effect = error
    diagnostics = mocker.spy(deployment_wait_manager.resource_client.deployment_operations, "list")

    if error:
        with pytest.raises(HttpResponseError) as exc:
            deployment_wait_manager._wait_for_deployment(poller, "deployment")
        assert exc.value is error
    else:
        assert deployment_wait_manager._wait_for_deployment(poller, "deployment") == poller.result.return_value
    diagnostics.assert_not_called()


@pytest.mark.parametrize(
    "page_count,stop_after_first_page,elapsed",
    [(2, False, 2), (2, True, 30), (1, False, 30), (1, False, 31), (2, False, 30), (2, False, 31)],
)
def test_wait_for_deployment_timeout_diagnostics(
    mocker, mocked_responses, deployment_wait_manager, page_count, stop_after_first_page, elapsed,
):
    timeout = OperationTimeoutError("Timed out after 3600 seconds; operation not canceled.")
    diagnostics = mocker.spy(deployment_wait_manager.resource_client.deployment_operations, "list")
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state", side_effect=timeout,
    )
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.monotonic",
        side_effect=[0, elapsed] if stop_after_first_page or page_count == 1 else [0, 1, elapsed],
    )
    url = (
        f"{ARM_ENDPOINT.rstrip('/')}/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/rg"
        "/deployments/deployment/operations"
    )
    next_link = f"{url}?api-version=2024-03-01&$skiptoken=next"
    operations = [
        {"properties": {"provisioningState": state, "targetResource": {"id": f"/resources/{state}"}}}
        for state in ["Running", "Accepted", "sUcCeEdEd", "Failed", "Canceled", "Cancelled"]
    ]
    operations.extend([{}, {"properties": {"provisioningState": "Running"}}])
    payload = {"value": operations}
    if page_count == 2:
        payload["nextLink"] = next_link
    mocked_responses.add(responses.GET, url, json=payload)
    if page_count == 2 and not stop_after_first_page:
        mocked_responses.add(
            responses.GET, next_link,
            json={"value": [
                {"properties": {"targetResource": {"id": "/resources/statusless"}}},
                {"properties": {
                    "provisioningState": "Creating",
                    "targetResource": {
                        "resourceType": "Microsoft.IoTOperations/instances/akriConnectorTemplates",
                        "resourceName": "instance/opcua",
                    },
                }},
            ]},
            match=[responses.matchers.query_param_matcher({"api-version": "2024-03-01", "$skiptoken": "next"})],
        )

    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    message = str(exc.value)
    assert exc.value.__cause__ is timeout
    assert "3600 seconds" in message
    assert "/resources/Running: Running" in message
    assert "/resources/Accepted: Accepted" in message
    for state in ["sUcCeEdEd", "Failed", "Canceled", "Cancelled"]:
        assert f"/resources/{state}" not in message
    arguments = f'--name "deployment" --resource-group "rg" --subscription "{ZEROED_SUBSCRIPTION}"'
    assert f"az deployment group show {arguments}" in message
    assert f"az deployment operation group list {arguments}" in message
    assert "has not been canceled" in message
    diagnostics.assert_called_once_with(
        resource_group_name="rg", deployment_name="deployment", top=100,
        retry_total=0, connection_timeout=5, read_timeout=5,
    )
    if stop_after_first_page:
        assert "may be incomplete" in message
        assert len(mocked_responses.calls) == 1
    else:
        assert "may be incomplete" not in message
        assert len(mocked_responses.calls) == page_count
        if page_count == 2:
            assert "/resources/statusless: Unknown" in message
            assert "Microsoft.IoTOperations/instances/akriConnectorTemplates/instance/opcua: Creating" in message


@pytest.mark.parametrize("failure", [403, 429, "connection"])
def test_wait_for_deployment_timeout_diagnostic_failure(
    mocker, mocked_responses, deployment_wait_manager, failure,
):
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state",
        side_effect=OperationTimeoutError("Timed out after 3600 seconds."),
    )
    url = (
        f"{ARM_ENDPOINT.rstrip('/')}/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/rg"
        "/deployments/deployment/operations"
    )
    if failure == "connection":
        mocked_responses.add(responses.GET, url, body=requests.exceptions.ConnectionError("Lookup unavailable"))
    else:
        mocked_responses.add(
            responses.GET, url, status=failure,
            json={"error": {"code": "LookupUnavailable", "message": "Lookup unavailable"}},
        )

    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    assert "3600 seconds" in str(exc.value)
    assert "Unable to retrieve deployment operations" in str(exc.value)
    assert "Lookup unavailable" in str(exc.value)
    assert "az deployment operation group list" in str(exc.value)
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize("outcome", ["empty", "terminal", "later-page-error"])
def test_wait_for_deployment_timeout_empty_or_partial_diagnostics(
    mocker, mocked_responses, deployment_wait_manager, outcome,
):
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state",
        side_effect=OperationTimeoutError("Timed out after 3600 seconds."),
    )
    url = (
        f"{ARM_ENDPOINT.rstrip('/')}/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/rg"
        "/deployments/deployment/operations"
    )
    state = "Succeeded" if outcome == "terminal" else "Running"
    payload = {"value": [] if outcome == "empty" else [{"properties": {
        "provisioningState": state, "targetResource": {"id": "/resources/template"},
    }}]}
    if outcome == "later-page-error":
        next_link = f"{url}?api-version=2024-03-01&$skiptoken=next"
        payload["nextLink"] = next_link
        mocked_responses.add(
            responses.GET, next_link, status=403,
            json={"error": {"code": "AuthorizationFailed", "message": "Cannot read next page"}},
            match=[responses.matchers.query_param_matcher({"api-version": "2024-03-01", "$skiptoken": "next"})],
        )
    mocked_responses.add(
        responses.GET, url, json=payload,
        match=[responses.matchers.query_param_matcher({"api-version": "2024-03-01", "$top": "100"})],
    )

    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    message = str(exc.value)
    if outcome == "later-page-error":
        assert "/resources/template: Running" in message
        assert "Unable to retrieve deployment operations" in message
        assert "Cannot read next page" in message
    else:
        assert "No pending resource operations were found" in message
        assert "/resources/template" not in message
    assert "az deployment operation group list" in message


@pytest.mark.parametrize("failure_page", [1, 2])
@pytest.mark.parametrize("content_type", ["application/json", "text/html", "text/plain"])
def test_wait_for_deployment_timeout_malformed_response(
    mocker, mocked_responses, deployment_wait_manager, failure_page, content_type,
):
    timeout = OperationTimeoutError("Timed out after 3600 seconds.")
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state", side_effect=timeout,
    )
    url = (
        f"{ARM_ENDPOINT.rstrip('/')}/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/rg"
        "/deployments/deployment/operations"
    )
    query = {"api-version": "2024-03-01", "$top": "100"}
    if failure_page == 2:
        next_link = f"{url}?api-version=2024-03-01&$skiptoken=next"
        mocked_responses.add(
            responses.GET, url,
            json={"value": [{"properties": {
                "provisioningState": "Running", "targetResource": {"id": "/resources/template"},
            }}], "nextLink": next_link},
            match=[responses.matchers.query_param_matcher(query)],
        )
        url = next_link
        query = {"api-version": "2024-03-01", "$skiptoken": "next"}
    mocked_responses.add(
        responses.GET, url, status=200, body="<html>Gateway error</html>", content_type=content_type,
        match=[responses.matchers.query_param_matcher(query)],
    )

    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    message = str(exc.value)
    assert exc.value.__cause__ is timeout
    assert "Timed out after 3600 seconds." in message
    assert "Unable to retrieve deployment operations:" in message
    assert ("/resources/template: Running" in message) == (failure_page == 2)
    arguments = f'--name "deployment" --resource-group "rg" --subscription "{ZEROED_SUBSCRIPTION}"'
    assert f"az deployment group show {arguments}" in message
    assert f"az deployment operation group list {arguments}" in message
    assert "The deployment has not been canceled." in message
    assert len(mocked_responses.calls) == failure_page


def test_deployment_what_if_timeout(mocker, deployment_wait_manager):
    mocker.patch("azext_edge.edge.util.az_client.POLL_RETRIES", 1)
    mocker.patch("azext_edge.edge.util.az_client.sleep")
    poller = Mock()
    poller.done.return_value = False
    deployment_wait_manager._headers = {}
    mocker.patch.object(
        deployment_wait_manager.resource_client.deployments, "begin_what_if", return_value=poller,
    )
    writes = mocker.spy(deployment_wait_manager.resource_client.deployments, "begin_create_or_update")
    diagnostics = mocker.spy(deployment_wait_manager.resource_client.deployment_operations, "list")

    with pytest.raises(OperationTimeoutError):
        deployment_wait_manager._deploy_template({}, {}, "deployment", what_if=True)

    poller.result.assert_not_called()
    writes.assert_not_called()
    diagnostics.assert_not_called()


@pytest.mark.parametrize("failure_page", [1, 2])
@pytest.mark.parametrize("payload", [
    {},
    {"value": None},
    {"value": 1},
    {"value": [None]},
    {"value": ["not-an-operation"]},
    {"value": [{"properties": []}]},
    {"value": [{"properties": {"provisioningState": 42, "targetResource": {"id": "/bad"}}}]},
    {"value": [{"properties": {"provisioningState": "Running", "targetResource": "not-an-object"}}]},
])
def test_wait_for_deployment_timeout_invalid_shape(
    mocker, mocked_responses, deployment_wait_manager, failure_page, payload,
):
    timeout = OperationTimeoutError("Timed out after 3600 seconds.")
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state", side_effect=timeout,
    )
    url = (
        f"{ARM_ENDPOINT.rstrip('/')}/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/rg"
        "/deployments/deployment/operations"
    )
    query = {"api-version": "2024-03-01", "$top": "100"}
    if failure_page == 2:
        next_link = f"{url}?api-version=2024-03-01&$skiptoken=next"
        mocked_responses.add(
            responses.GET, url,
            json={"value": [{"properties": {
                "provisioningState": "Running", "targetResource": {"id": "/resources/retained"},
            }}], "nextLink": next_link},
            match=[responses.matchers.query_param_matcher(query)],
        )
        url = next_link
        query = {"api-version": "2024-03-01", "$skiptoken": "next"}
    mocked_responses.add(
        responses.GET, url, json=payload, match=[responses.matchers.query_param_matcher(query)],
    )

    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    message = str(exc.value)
    assert exc.value.__cause__ is timeout
    assert "Timed out after 3600 seconds." in message
    assert "Unable to retrieve deployment operations:" in message
    assert ("/resources/retained: Running" in message) == (failure_page == 2)
    assert "az deployment group show" in message
    assert "az deployment operation group list" in message
    assert "The deployment has not been canceled." in message


@pytest.mark.parametrize("shell", ["bash", "cmd", "pwsh"])
def test_wait_for_deployment_inspection_command_quoting(mocker, deployment_wait_manager, shell):
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is not available")
    deployment_wait_manager._targets.resource_group_name = "rg(prod)"
    mocker.patch(
        "azext_edge.edge.providers.orchestration.work.wait_for_terminal_state",
        side_effect=OperationTimeoutError("Timed out."),
    )
    mocker.patch.object(
        deployment_wait_manager.resource_client.deployment_operations, "list",
        side_effect=HttpResponseError("Lookup failed"),
    )
    with pytest.raises(OperationTimeoutError) as exc:
        deployment_wait_manager._wait_for_deployment(Mock(), "deployment")

    for line in str(exc.value).splitlines():
        if not line.startswith("  az deployment "):
            continue
        arguments = line[line.index("--name"):]
        command = f'"{sys.executable}" -c "import sys; print(repr(sys.argv[1:]))" {arguments}'
        if shell == "bash":
            invocation = [executable, "-c", command]
        elif shell == "cmd":
            # A list would apply C-runtime escaping, which cmd does not understand.
            invocation = command
        else:
            invocation = [executable, "-NoProfile", "-NonInteractive", "-Command", f"& {command}"]
        result = subprocess.run(
            invocation, shell=shell == "cmd", executable=executable if shell == "cmd" else None,
            check=True, capture_output=True, text=True, timeout=15,
        )
        assert ast.literal_eval(result.stdout.strip()) == [
            "--name", "deployment", "--resource-group", "rg(prod)", "--subscription", ZEROED_SUBSCRIPTION,
        ]


@pytest.mark.parametrize("phase", ["enablement", "extension", "instance", "resources"])
@pytest.mark.parametrize("no_progress", [False, True])
def test_init_create_timeout_stops_workflow(
    mocker, mocked_cmd, mocked_responses, mocked_sleep, phase, no_progress,
):
    from azext_edge.edge.commands_edge import create_instance, init

    scenario = build_target_scenario(no_preflight=True, no_progress=no_progress)
    action = "init" if phase == "enablement" else "create"
    servgen = ServiceGenerator(
        scenario=scenario, mocked_responses=mocked_responses, action=action,
        omit_http_methods=frozenset([responses.PUT]) if phase == "enablement" else frozenset(),
    )
    original_deploy = WorkManager._deploy_template
    pending_poller = Mock()
    pending_poller.done.return_value = False

    def deploy(manager, content, parameters, deployment_name, what_if=False):
        if not what_if and deployment_name.startswith(f"aziotops.{phase}."):
            return pending_poller
        return original_deploy(manager, content, parameters, deployment_name, what_if)

    mocker.patch.object(WorkManager, "_deploy_template", autospec=True, side_effect=deploy)
    mocker.patch("azext_edge.edge.util.az_client.POLL_RETRIES", 1)
    complete_step = mocker.spy(WorkManager, "_complete_step")
    stop_display = mocker.spy(WorkManager, "_stop_display")
    user_result = mocker.spy(WorkManager, "_get_user_result")
    mocked_responses.add(
        responses.GET,
        re.compile(r".*/deployments/aziotops\." + phase + r"\.[^/]+/operations.*"),
        json={"value": [{"properties": {
            "provisioningState": "Running",
            "targetResource": {"id": "/resources/stuck-opcua-template"},
        }}]},
    )
    arguments = {
        "cmd": mocked_cmd,
        "cluster_name": scenario["cluster"]["name"],
        "resource_group_name": scenario["resourceGroup"],
        "no_preflight": True,
        "no_progress": no_progress,
    }
    if action == "create":
        arguments.update({
            "instance_name": scenario["instance"]["name"],
            "schema_registry_resource_id": scenario["schemaRegistry"]["id"],
            "adr_namespace_resource_id": scenario["adrNamespace"]["id"],
        })

    with pytest.raises(OperationTimeoutError) as exc:
        (init if action == "init" else create_instance)(**arguments)

    assert f"Deployment: aziotops.{phase}." in str(exc.value)
    assert "/resources/stuck-opcua-template: Running" in str(exc.value)
    pending_poller.result.assert_not_called()
    user_result.assert_not_called()
    stop_display.assert_called_once()
    manager = stop_display.call_args.args[0]
    if not no_progress:
        assert not manager._live.is_started
    completed = [call.kwargs["completed_step"] for call in complete_step.call_args_list]
    assert WorkStepKey.DEPLOY_RESOURCES not in completed
    if phase in {"extension", "instance"}:
        assert WorkStepKey.DEPLOY_INSTANCE not in completed
    if phase == "enablement":
        assert WorkStepKey.DEPLOY_ENABLEMENT not in completed
    assert not servgen.call_map[CallKey.PUT_SCHEMA_REGISTRY_RA]


@pytest.mark.parametrize(
    "cloud_name,use_preview",
    [("AzureCloud", False), ("AzureCloud", True), ("AzureUSGovernment", False)],
)
@pytest.mark.parametrize("dependency_overrides", [False, True])
def test_create_description_shows_only_aio_without_changing_dependency_versions(
    cloud_name, use_preview, dependency_overrides,
):
    profile = get_runtime_catalog(cloud_name).for_create(use_preview=use_preview)
    overrides = (
        {"cm_version": "1.2.2", "cm_train": "preview", "ssc_version": "1.6.1", "ssc_train": "preview"}
        if dependency_overrides else {}
    )
    manager = WorkManager.__new__(WorkManager)
    manager._targets = InitTargets("cluster", "rg", cloud_name=cloud_name, runtime_profile=profile, **overrides)
    instance_versions = deepcopy(manager._targets.get_extension_versions(False))
    foundation_versions = deepcopy(manager._targets.get_extension_versions())
    aio = instance_versions[EXTENSION_MONIKER_OPS]

    assert manager._format_instance_desc() == f"[dim]v{aio['version']} {aio['train']}"
    enablement = manager._format_enablement_desc()
    for moniker, target in foundation_versions.items():
        assert f"{moniker}: {target['version']} {target['train']}" in enablement
    assert manager._targets.get_extension_versions(False) == instance_versions
    assert manager._targets.get_extension_versions() == foundation_versions


path_pattern_base = r"^/subscriptions/[0-9a-fA-F-]+/resourcegroups/[a-zA-Z0-9]+"
STANDARD_HEADERS = {"content-type": "application/json"}

OMIT_WRITE_METHODS = frozenset([responses.PUT, responses.POST])
OMIT_ALL_METHODS = frozenset([responses.PUT, responses.POST, responses.GET, responses.HEAD])

HEALTH_UNAVAILABLE_BASIC = {
    "code": 200,
    "body": {
        "properties": {
            "availabilityState": "Unavailable",
            "summary": "The cluster is experiencing issues.",
            "reasonType": "PlatformInitiated",
        }
    },
}

HEALTH_AVAILABLE = {
    "code": 200,
    "body": {"properties": {"availabilityState": "Available"}},
}

HEALTH_UNKNOWN = {
    "code": 200,
    "body": {"properties": {"availabilityState": "Unknown"}},
}

HEALTH_UNAVAILABLE_WITH_CHRONICITY = {
    "code": 200,
    "body": {
        "properties": {
            "availabilityState": "Unavailable",
            "summary": "Transient issue detected.",
            "reasonType": "PlatformInitiated",
            "reasonChronicity": "Transient",
        }
    },
}

AUTHZ_FAILURE = {
    "code": 403,
    "body": {"error": {"code": "AuthorizationFailed", "message": "Access denied."}},
}


RESOURCE_NOT_FOUND_ERROR = {
    "code": 404,
    "body": {
        "error": {
            "code": "ResourceNotFound",
            "message": "The Resource was not found.",
        }
    },
}

UNAUTHORIZED_NAMESPACE_ERROR = {
    "code": 400,
    "body": {
        "error": {
            "code": "UnauthorizedNamespaceError",
            "message": "The namespace is not authorized for custom locations. "
            "Please enable the custom locations feature.",
        }
    },
}


class ExpectedAPIVersion(Enum):
    CONNECTED_CLUSTER = "2024-07-15-preview"
    CLUSTER_EXTENSION = "2023-05-01"
    RESOURCE = "2024-03-01"
    SCHEMA_REGISTRY = DEFAULT_DEVICEREGISTRY_MGMT_API_VERSION.value
    ADR_NAMESPACE = DEFAULT_DEVICEREGISTRY_MGMT_API_VERSION.value
    AUTHORIZATION = "2022-04-01"
    CUSTOM_LOCATION = "2021-08-31-preview"
    GRAPH = "2022-10-01"
    RESOURCE_HEALTH = "2025-05-01"


class CallKey(Enum):
    CONNECT_RESOURCE_MANAGER = "connectResourceManager"
    GET_CLUSTER = "getCluster"
    GET_RESOURCE_PROVIDERS = "getResourceProviders"
    GET_RESOURCE_HEALTH = "getResourceHealth"
    DEPLOY_INIT_WHATIF = "deployInitWhatIf"
    DEPLOY_INIT = "deployInit"
    GET_SCHEMA_REGISTRY = "getSchemaRegistry"
    GET_ADR_NAMESPACE = "getAdrNamespace"
    GET_CLUSTER_EXTENSIONS = "getClusterExtensions"
    GET_EXISTING_DEPLOYMENTS = "getExistingDeployments"
    GET_SCHEMA_REGISTRY_RA = "getSchemaRegistryRoleAssignments"
    PUT_SCHEMA_REGISTRY_RA = "putSchemaRegistryRoleAssignment"
    DEPLOY_CREATE_WHATIF = "deployCreateWhatIf"
    DEPLOY_CREATE_EXT = "deployCreateExtension"
    DEPLOY_CREATE_INSTANCE = "deployCreateInstance"
    DEPLOY_CREATE_RESOURCES = "deployCreateResources"
    CREATE_CUSTOM_LOCATION = "createCustomLocation"


CL_EXTENSION_TYPES = ["microsoft.azure.secretstore", "microsoft.iotoperations"]


class ExceptionMeta(NamedTuple):
    exc_type: Type[Exception]
    exc_msg: Optional[Union[str, List[str], re.Pattern]] = None


class ServiceGenerator:
    def __init__(self, scenario: dict, mocked_responses: responses, action: str = "init", **overrides):
        self.scenario = scenario
        self.mocked_responses = mocked_responses
        self._action = action
        self.call_map: Dict[CallKey, List[RequestKPIs]] = {}
        self._reset_call_map()
        self._bootstrap(**overrides)

    def _bootstrap(self, **kwargs):
        override_omit_http_method = kwargs.get("omit_http_methods", frozenset([]))
        omit_methods: Optional[FrozenSet[str]] = self.scenario.get("omitHttpMethods")
        if not omit_methods:
            omit_methods = frozenset([])

        omit_methods = omit_methods.union(override_omit_http_method)
        # Resource Graph POST is a read. Negative create tests still allow discovery
        # while rejecting every deployment/provider-registration write.
        if responses.POST in omit_methods:
            self.mocked_responses.assert_all_requests_are_fired = False
            self.mocked_responses.add_callback(
                method=responses.POST,
                url=re.compile(r"https://management\.azure\.com/providers/Microsoft\.ResourceGraph/resources.*"),
                callback=self._handle_requests,
            )
        for method in [
            responses.GET,
            responses.HEAD,
            responses.POST,
            responses.PUT,
        ]:
            if method not in omit_methods:
                self.mocked_responses.add_callback(
                    method=method, url=re.compile(r".*"), callback=self._handle_requests
                )
        self._reset_call_map()

    def _reset_call_map(self):
        self.call_map = {}
        for key in CallKey:
            self.call_map[key] = []

    def _handle_requests(self, request: requests.PreparedRequest) -> Optional[tuple]:
        request_kpis = get_request_kpis(request)
        for handler in [self._handle_common, self._handle_init, self._handle_cl_create, self._handle_create]:
            handler_response = handler(request_kpis)
            if handler_response:
                return handler_response

        raise RuntimeError(f"No match for {request_kpis.method} {request_kpis.url}.")

    def _handle_common(self, request_kpis: RequestKPIs) -> Optional[tuple]:
        # return (status_code, headers, body)
        if request_kpis.method == responses.HEAD:
            if request_kpis.url == ARM_ENDPOINT:
                self.call_map[CallKey.CONNECT_RESOURCE_MANAGER].append(request_kpis)
                return (200, {}, None)

        if request_kpis.method == responses.GET:
            if request_kpis.path_url == f"/subscriptions/{ZEROED_SUBSCRIPTION}/providers":
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                self.call_map[CallKey.GET_RESOURCE_PROVIDERS].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps(self.scenario["providerNamespace"]))

            if request_kpis.path_url == (
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourcegroups/{self.scenario['resourceGroup']}"
                f"/providers/Microsoft.Kubernetes/connectedClusters/{self.scenario['cluster']['name']}"
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.CONNECTED_CLUSTER.value
                self.call_map[CallKey.GET_CLUSTER].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps(self.scenario["cluster"]))

            if "/providers/Microsoft.ResourceHealth/availabilityStatuses/current" in request_kpis.path_url:
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE_HEALTH.value
                assert (
                    request_kpis.params.get("$expand") == "recommendedactions"
                ), "Expected $expand=recommendedactions query parameter for health API call"
                self._assert_correlation_headers(request_kpis)
                self.call_map[CallKey.GET_RESOURCE_HEALTH].append(request_kpis)
                api_control = self.scenario["apiControl"][CallKey.GET_RESOURCE_HEALTH]
                # Support sequence responses for retry testing
                if isinstance(api_control, list):
                    call_index = min(
                        len(self.call_map[CallKey.GET_RESOURCE_HEALTH]) - 1,
                        len(api_control) - 1,
                    )
                    api_control = api_control[call_index]
                return (api_control["code"], STANDARD_HEADERS, json.dumps(api_control["body"]))

    def _handle_init(self, request_kpis: RequestKPIs):
        url_deployment_seg = r"/providers/Microsoft\.Resources/deployments/aziotops\.enablement\.[a-zA-Z0-9\.-]+"
        if request_kpis.method == responses.POST:
            if re.match(
                path_pattern_base + url_deployment_seg + r"/whatIf$",
                request_kpis.path_url,
            ):
                self._assert_correlation_headers(request_kpis)
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                assert f"/resourcegroups/{self.scenario['resourceGroup']}/" in request_kpis.path_url
                assert_init_deployment_body(body_str=request_kpis.body_str, target_scenario=self.scenario)
                self.call_map[CallKey.DEPLOY_INIT_WHATIF].append(request_kpis)
                api_control = self.scenario["apiControl"][CallKey.DEPLOY_INIT_WHATIF]
                return (api_control["code"], STANDARD_HEADERS, json.dumps(api_control["body"]))

        if request_kpis.method == responses.PUT:
            if re.match(
                path_pattern_base + url_deployment_seg,
                request_kpis.path_url,
            ):
                self._assert_correlation_headers(request_kpis)
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                assert f"/resourcegroups/{self.scenario['resourceGroup']}/" in request_kpis.path_url
                assert_init_deployment_body(body_str=request_kpis.body_str, target_scenario=self.scenario)
                self.call_map[CallKey.DEPLOY_INIT].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps({}))

    def _handle_cl_create(self, request_kpis: RequestKPIs):
        if request_kpis.method == responses.PUT:
            self._assert_correlation_headers(request_kpis)
            scenario_cl_name = self.scenario["customLocation"]["name"]
            scenario_namespace = self.scenario["instance"]["namespace"] or "azure-iot-operations"
            if not scenario_cl_name:
                scenario_cl_name = get_default_cl_name(
                    resource_group_name=self.scenario["resourceGroup"],
                    cluster_name=self.scenario["cluster"]["name"],
                    namespace=scenario_namespace,
                )
            if request_kpis.path_url == (
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourceGroups/{self.scenario['resourceGroup']}"
                f"/providers/Microsoft.ExtendedLocation/customLocations/{scenario_cl_name}"
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.CUSTOM_LOCATION.value
                cl_payload = json.loads(request_kpis.body_str)
                assert cl_payload["properties"]["hostResourceId"] == self.scenario["cluster"]["id"]
                cl_create_call_len = len(self.call_map.get(CallKey.CREATE_CUSTOM_LOCATION, []))
                expected_ext_ids = self.scenario["cluster"]["extensions"]["value"]
                types_in_play = ["microsoft.azure.secretstore"] if not cl_create_call_len else CL_EXTENSION_TYPES
                expected_cl_ext_ids = set(
                    ext["id"] for ext in expected_ext_ids if ext["properties"]["extensionType"] in types_in_play
                )
                assert set(cl_payload["properties"]["clusterExtensionIds"]) == expected_cl_ext_ids
                self.call_map[CallKey.CREATE_CUSTOM_LOCATION].append(request_kpis)

                api_control = self.scenario["apiControl"][CallKey.CREATE_CUSTOM_LOCATION]
                status_code = api_control.get("code", 200)
                response_body = (
                    api_control.get("body") if api_control.get("body") else json.loads(request_kpis.body_str)
                )
                return (status_code, STANDARD_HEADERS, json.dumps(response_body))

    def _handle_create(self, request_kpis: RequestKPIs):
        if request_kpis.method == responses.GET:
            if request_kpis.path_url == self.scenario["schemaRegistry"]["id"]:
                api_control: dict = self.scenario["apiControl"][CallKey.GET_SCHEMA_REGISTRY]
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.SCHEMA_REGISTRY.value
                self.call_map[CallKey.GET_SCHEMA_REGISTRY].append(request_kpis)
                return (
                    api_control.get("code", 200),
                    STANDARD_HEADERS,
                    json.dumps(api_control.get("body", self.scenario["schemaRegistry"])),
                )

            if request_kpis.path_url == self.scenario["adrNamespace"]["id"]:
                api_control: dict = self.scenario["apiControl"][CallKey.GET_ADR_NAMESPACE]
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.ADR_NAMESPACE.value
                self.call_map[CallKey.GET_ADR_NAMESPACE].append(request_kpis)
                return (
                    api_control.get("code", 200),
                    STANDARD_HEADERS,
                    json.dumps(api_control.get("body", self.scenario["adrNamespace"])),
                )

            if request_kpis.path_url == (
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourceGroups/{self.scenario['resourceGroup']}"
                f"/providers/microsoft.deviceregistry/schemaRegistries/{self.scenario['schemaRegistry']['name']}"
                f"/providers/Microsoft.Authorization/roleAssignments"
            ):
                ops_ext_identity = self._get_extension_identity()
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.AUTHORIZATION.value
                assert request_kpis.params["$filter"] == f"principalId eq '{ops_ext_identity['principalId']}'"
                self.call_map[CallKey.GET_SCHEMA_REGISTRY_RA].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps(self.scenario["schemaRegistry"]["roleAssignments"]))

            if request_kpis.path_url == (
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourceGroups/{self.scenario['resourceGroup']}"
                f"/providers/Microsoft.Kubernetes/connectedClusters/{self.scenario['cluster']['name']}"
                f"/providers/Microsoft.KubernetesConfiguration/extensions"
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.CLUSTER_EXTENSION.value
                self.call_map[CallKey.GET_CLUSTER_EXTENSIONS].append(request_kpis)
                extensions = self.scenario["cluster"]["extensions"]
                if not self.call_map[CallKey.DEPLOY_CREATE_EXT] and not self.scenario.get("existing_ops_extension"):
                    extensions = {"value": [
                        ext for ext in extensions["value"]
                        if ext["properties"]["extensionType"].lower() != EXTENSION_TYPE_OPS
                    ]}
                return (200, STANDARD_HEADERS, json.dumps(extensions))

        if request_kpis.method == responses.PUT:
            self._assert_correlation_headers(request_kpis)
            url_resources_seg = get_deployment_path_regex("extension")
            if re.match(
                path_pattern_base + url_resources_seg,
                request_kpis.path_url,
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                assert f"/resourcegroups/{self.scenario['resourceGroup']}/" in request_kpis.path_url
                assert_instance_deployment_body(
                    body_str=request_kpis.body_str, target_scenario=self.scenario, phase=InstancePhase.EXT
                )
                self.call_map[CallKey.DEPLOY_CREATE_EXT].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps({}))

            url_resources_seg = get_deployment_path_regex("instance")
            if re.match(
                path_pattern_base + url_resources_seg,
                request_kpis.path_url,
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                assert f"/resourcegroups/{self.scenario['resourceGroup']}/" in request_kpis.path_url
                assert_instance_deployment_body(
                    body_str=request_kpis.body_str, target_scenario=self.scenario, phase=InstancePhase.INSTANCE
                )
                self.call_map[CallKey.DEPLOY_CREATE_INSTANCE].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps({}))

            url_resources_seg = get_deployment_path_regex("resources")
            if re.match(
                path_pattern_base + url_resources_seg,
                request_kpis.path_url,
            ):
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.RESOURCE.value
                assert f"/resourcegroups/{self.scenario['resourceGroup']}/" in request_kpis.path_url
                assert_instance_deployment_body(
                    body_str=request_kpis.body_str, target_scenario=self.scenario, phase=InstancePhase.RESOURCES
                )
                self.call_map[CallKey.DEPLOY_CREATE_RESOURCES].append(request_kpis)
                return (200, STANDARD_HEADERS, json.dumps({}))

            if request_kpis.path_url.startswith(
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourceGroups/{self.scenario['resourceGroup']}"
                f"/providers/microsoft.deviceregistry/schemaRegistries/{self.scenario['schemaRegistry']['name']}"
                f"/providers/Microsoft.Authorization/roleAssignments/"
            ):
                ops_ext_identity = self._get_extension_identity()
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.AUTHORIZATION.value
                body = json.loads(request_kpis.body_str)
                expected_role_def_id = self.scenario.get("custom_sr_role_id") or ROLE_DEF_FORMAT_STR.format(
                    subscription_id=ZEROED_SUBSCRIPTION,
                    role_id=AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
                )
                assert body["properties"]["roleDefinitionId"] == expected_role_def_id
                assert body["properties"]["principalId"] == ops_ext_identity["principalId"]
                assert body["properties"]["principalType"] == "ServicePrincipal"
                self.call_map[CallKey.PUT_SCHEMA_REGISTRY_RA].append(request_kpis)
                api_control = self.scenario["apiControl"][CallKey.PUT_SCHEMA_REGISTRY_RA]

                return (api_control["code"], STANDARD_HEADERS, json.dumps(api_control["body"]))

        if request_kpis.method == responses.POST:
            if request_kpis.path_url == "/providers/Microsoft.ResourceGraph/resources":
                assert request_kpis.params["api-version"] == ExpectedAPIVersion.GRAPH.value
                self.call_map[CallKey.GET_EXISTING_DEPLOYMENTS].append(request_kpis)
                api_control = self.scenario["apiControl"][CallKey.GET_EXISTING_DEPLOYMENTS]

                return (api_control["code"], STANDARD_HEADERS, json.dumps(api_control["body"]))

    def _get_extension_identity(self, extension_type: str = EXTENSION_TYPE_OPS) -> Optional[dict]:
        for ext in self.scenario["cluster"]["extensions"]["value"]:
            if ext["properties"]["extensionType"] == extension_type:
                return ext.get("identity")

    def _assert_correlation_headers(self, request_kpis: RequestKPIs):
        """
        Assert correlation headers are present on the request.
        """
        assert request_kpis.headers.get("x-ms-correlation-request-id"), "Missing x-ms-correlation-request-id header"
        assert (
            request_kpis.headers.get("CommandName") == f"iot ops {self._action}"
        ), f"Expected CommandName 'iot ops {self._action}', got '{request_kpis.headers.get('CommandName')}'"


def get_deployment_path_regex(kind="instance") -> str:
    return r"/providers/Microsoft\.Resources/deployments/aziotops\." + kind + r"\.[a-zA-Z0-9\.-]+"


def build_target_scenario(
    extension_config_settings: Optional[dict] = None,
    omit_extension_types: Optional[FrozenSet[str]] = None,
    omit_http_methods: Optional[FrozenSet[str]] = None,
    raises: Optional[ExceptionMeta] = None,
    **kwargs,
) -> dict:
    schema_registry_name: str = generate_random_string()
    adr_namespace_name: str = generate_random_string()
    resource_group_name = generate_random_string()

    expected_extension_types: List[str] = list(OPS_EXTENSION_DEPS)
    expected_extension_types.append(EXTENSION_TYPE_OPS)
    if omit_extension_types:
        for ext_type in omit_extension_types:
            expected_extension_types.remove(ext_type)

    default_extensions_config = {
        ext_type: {
            "id": generate_random_string(),
            "properties": {
                "extensionType": ext_type,
                "provisioningState": PROVISIONING_STATE_SUCCESS,
                "configurationSettings": {},
            },
        }
        for ext_type in expected_extension_types
    }
    if EXTENSION_TYPE_OPS in default_extensions_config:
        default_extensions_config[EXTENSION_TYPE_OPS]["identity"] = {"principalId": generate_random_string()}

    if extension_config_settings:
        default_extensions_config.update(extension_config_settings)
    extensions_list = list(default_extensions_config.values())

    payload = {
        "instance": {"name": generate_random_string(), "description": None, "namespace": None, "tags": None},
        "enableRsyncRules": None,
        "location": None,
        "resourceGroup": resource_group_name,
        "cluster": {
            "id": generate_random_string(),
            "name": generate_random_string(),
            "location": generate_random_string(),
            "properties": {
                "provisioningState": PROVISIONING_STATE_SUCCESS,
                "connectivityStatus": ClusterConnectStatus.CONNECTED.value,
                "totalNodeCount": 1,
            },
            "extensions": {"value": extensions_list},
        },
        "customLocation": {"name": None},
        "providerNamespace": {
            "value": [
                {"namespace": namespace, "registrationState": "Registered"}
                for namespace in RP_NAMESPACE_SET.union(RP_NAMESPACE_OPTIONAL_SET)
            ]
        },
        "trust": {"userTrust": None, "settings": None},
        "enableFaultTolerance": None,
        "check_cluster": None,
        "ensure_latest": None,
        "schemaRegistry": {
            "id": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="microsoft.deviceregistry",
                resource_path=f"/schemaRegistries/{schema_registry_name}",
            ),
            "name": schema_registry_name,
            "roleAssignments": {"value": []},
        },
        "adrNamespace": {
            "id": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="microsoft.deviceregistry",
                resource_path=f"/namespaces/{adr_namespace_name}",
            ),
            "name": adr_namespace_name,
        },
        "dataflow": {"profileInstances": None},
        "broker": {},
        "no_progress": True,
        "no_preflight": None,
        "raises": raises,
        "omitHttpMethods": omit_http_methods,
        "apiControl": {
            CallKey.DEPLOY_INIT_WHATIF: {"code": 200, "body": {"status": PROVISIONING_STATE_SUCCESS}},
            CallKey.DEPLOY_CREATE_WHATIF: {"code": 200, "body": {"status": PROVISIONING_STATE_SUCCESS}},
            CallKey.PUT_SCHEMA_REGISTRY_RA: {"code": 200, "body": {}},
            CallKey.GET_EXISTING_DEPLOYMENTS: {"code": 200, "body": {"data": []}},
            CallKey.GET_SCHEMA_REGISTRY: {"code": 200, "body": {}},
            CallKey.GET_ADR_NAMESPACE: {"code": 200, "body": {}},
            CallKey.GET_RESOURCE_HEALTH: {"code": 200, "body": {"properties": {"availabilityState": "Available"}}},
            CallKey.CREATE_CUSTOM_LOCATION: {"code": 200, "body": {}},
        },
    }
    if "cluster_properties" in kwargs:
        payload["cluster"]["properties"].update(kwargs["cluster_properties"])
        kwargs.pop("cluster_properties")
    if "broker" in kwargs:
        payload["broker"].update(kwargs["broker"])
        kwargs.pop("broker")
    if "apiControl" in kwargs:
        for k in kwargs["apiControl"]:
            payload["apiControl"][k] = kwargs["apiControl"][k]
        kwargs.pop("apiControl")

    payload.update(**kwargs)
    return payload


def assert_call_map(expected_call_count_map: dict, call_map: dict):
    for key in call_map:
        expected_count = 0
        if key in expected_call_count_map:
            expected_count = expected_call_count_map[key]
        assert len(call_map[key]) == expected_count, f"{key} has unexpected call(s)."


def assert_health_sleep(mocked_sleep: dict, target_scenario: dict, expected_health_calls: int) -> None:
    expected_health_retries = max(0, expected_health_calls - 1)
    health_sleep_calls = [
        c
        for c in mocked_sleep["work.sleep"].call_args_list
        if c.args == (target_scenario.get("health_checks_interval", DEFAULT_HEALTH_CHECKS_INTERVAL),)
    ]
    assert (
        len(health_sleep_calls) == expected_health_retries
    ), f"Expected {expected_health_retries} health retry sleep(s), got {len(health_sleep_calls)}"


def assert_exception(
    expected_exc_meta: ExceptionMeta,
    call_func: Callable,
    call_kwargs: dict,
    exclude_from_exc_msg: Optional[List[str]] = None,
):
    with pytest.raises(expected_exc_meta.exc_type) as e:
        call_func(**call_kwargs)
    exc_msg = str(e.value)
    if expected_exc_meta.exc_msg:
        if isinstance(expected_exc_meta.exc_msg, list):
            for msg_seg in expected_exc_meta.exc_msg:
                assert msg_seg in exc_msg, f"Expected '{msg_seg}' in error message: {exc_msg}"
        elif isinstance(expected_exc_meta.exc_msg, re.Pattern):
            assert expected_exc_meta.exc_msg.match(exc_msg)
        else:
            assert expected_exc_meta.exc_msg in exc_msg

    if exclude_from_exc_msg:
        for excluded_msg in exclude_from_exc_msg:
            assert excluded_msg not in exc_msg, f"'{excluded_msg}' should NOT be in error message: {exc_msg}"


@pytest.mark.parametrize(
    "target_scenario",
    [
        build_target_scenario(),
        build_target_scenario(
            trust={"userTrust": True},
        ),
        build_target_scenario(
            cluster_properties={"connectivityStatus": "Disconnected"},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="connectivityStatus is not Connected.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            apiControl={CallKey.DEPLOY_INIT_WHATIF: {"code": 200, "body": {"status": "Failed"}}},
            raises=ExceptionMeta(
                exc_type=AzureResponseError,
                exc_msg=json.dumps({"status": "Failed"}, indent=2),
            ),
            omit_http_methods=frozenset([responses.PUT]),
        ),
        build_target_scenario(
            check_cluster=True,
        ),
        build_target_scenario(
            check_cluster=False,
        ),
        # Basic unavailable scenario
        build_target_scenario(
            health_checks_max=1,
            apiControl={CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_BASIC},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "The cluster is experiencing issues.",
                    "PlatformInitiated",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with full details: title, resolutionETA (platform context), and recommendedActions
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "title": "Degraded",
                            "summary": "The cluster is experiencing critical issues.",
                            "reasonType": "PlatformInitiated",
                            "context": "Platform",
                            "resolutionETA": "2026-01-14T00:57:02Z",
                            "recommendedActions": [
                                {
                                    "action": "Check the <action>cluster connectivity</action> status.",
                                    "actionUrl": "https://docs.microsoft.com/connectivity",
                                },
                                {
                                    "action": "Review <action>node health</action> in the portal.",
                                    "actionUrl": "https://docs.microsoft.com/node-health",
                                },
                            ],
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Status: Degraded",
                    "Summary: The cluster is experiencing critical issues.",
                    "Reason: PlatformInitiated",
                    "Expected Resolution: 2026-01-14T00:57:02Z",
                    "Recommended Actions:",
                    # XML tags should be stripped
                    "Check the cluster connectivity status.",
                    "https://docs.microsoft.com/connectivity",
                    "Review node health in the portal.",
                    "https://docs.microsoft.com/node-health",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with non-platform context - resolutionETA should NOT appear in error
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "title": "User Action Required",
                            "summary": "User-initiated maintenance in progress.",
                            "reasonType": "UserInitiated",
                            "context": "Not Applicable",
                            "resolutionETA": "2026-01-14T00:57:02Z",
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Status: User Action Required",
                    "Summary: User-initiated maintenance in progress.",
                    "Reason: UserInitiated",
                ],
            ),
            exclude_from_exc_msg=["Expected Resolution:"],
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Cluster health unknown - should pass through
        build_target_scenario(
            apiControl={CallKey.GET_RESOURCE_HEALTH: HEALTH_UNKNOWN},
        ),
        # Cluster health Available - should pass through
        build_target_scenario(
            apiControl={CallKey.GET_RESOURCE_HEALTH: HEALTH_AVAILABLE},
        ),
        # Resource Health API failure (403) - should pass through gracefully
        build_target_scenario(
            apiControl={CallKey.GET_RESOURCE_HEALTH: AUTHZ_FAILURE},
        ),
        build_target_scenario(
            no_preflight=True,
        ),
        # Unavailable with minimal info - only summary
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "summary": "Cluster unavailable.",
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Cluster unavailable.",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Cluster provisioningState is not Succeeded
        build_target_scenario(
            cluster_properties={"provisioningState": "Failed"},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="provisioningState is not Succeeded.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Retry recovery: unavailable then available - should succeed after retry
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_AVAILABLE,
                ],
            },
            expected_health_calls=2,
        ),
        # health_checks_max=0 skips health check entirely
        build_target_scenario(
            health_checks_max=0,
            expected_health_calls=0,
        ),
        # ResourceHealth RP registration failure - health check skipped gracefully
        build_target_scenario(
            providerNamespace={
                "value": [
                    {"namespace": ns, "registrationState": "Registered"} for ns in RP_NAMESPACE_SET
                ] + [{"namespace": HEALTH_PROVIDER, "registrationState": "NotRegistered"}]
            },
            expected_health_calls=0,
        ),
        # health_checks_max=1 with unavailable - fail immediately, no retry
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_BASIC,
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="is currently unavailable",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with reasonChronicity - observability logging, still exhausts retries
        build_target_scenario(
            health_checks_max=2,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_WITH_CHRONICITY,
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Transient issue detected.",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # API error mid-retry: unavailable then 403 - should proceed
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    AUTHZ_FAILURE,
                ],
            },
            expected_health_calls=2,
        ),
        # All retries exhausted at default max (4) - blocks deployment
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_BASIC,
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "The cluster is experiencing issues.",
                    "PlatformInitiated",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Custom health_checks_interval with retry recovery
        build_target_scenario(
            health_checks_interval=10,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_AVAILABLE,
                ],
            },
            expected_health_calls=3,
        ),
        # Negative health_checks_max raises InvalidArgumentValueError
        build_target_scenario(
            health_checks_max=-1,
            raises=ExceptionMeta(
                exc_type=InvalidArgumentValueError,
                exc_msg="--health-checks-max must be >= 0",
            ),
            omit_http_methods=OMIT_ALL_METHODS,
        ),
        # Negative health_checks_interval raises InvalidArgumentValueError
        build_target_scenario(
            health_checks_interval=-1,
            raises=ExceptionMeta(
                exc_type=InvalidArgumentValueError,
                exc_msg="--health-checks-int must be >= 0",
            ),
            omit_http_methods=OMIT_ALL_METHODS,
        ),
    ],
)
def test_iot_ops_init(
    mocked_cmd: Mock,
    mocked_responses: responses,
    mocked_sleep: Mock,
    spy_work_displays: Dict[str, Mock],
    mock_prechecks: Dict[str, Mock],
    mocked_config: Mock,
    mocked_verify_arc_cluster_config: Mock,
    target_scenario: dict,
):
    servgen = ServiceGenerator(scenario=target_scenario, mocked_responses=mocked_responses, action="init")
    from azext_edge.edge.commands_edge import init

    init_call_kwargs = {
        "cmd": mocked_cmd,
        "cluster_name": target_scenario["cluster"]["name"],
        "resource_group_name": target_scenario["resourceGroup"],
    }
    if target_scenario["trust"]["userTrust"]:
        init_call_kwargs["user_trust"] = target_scenario["trust"]["userTrust"]

    optional_flags = ["no_progress", "ensure_latest", "check_cluster", "no_preflight"]
    for key in optional_flags:
        if target_scenario.get(key) is not None:
            init_call_kwargs[key] = target_scenario[key]

    for key in ["health_checks_max", "health_checks_interval"]:
        if key in target_scenario:
            init_call_kwargs[key] = target_scenario[key]

    preflight_calls = int(not bool(target_scenario.get("no_preflight")))

    exc_meta: Optional[ExceptionMeta] = target_scenario.get("raises")
    if exc_meta:
        assert_exception(
            expected_exc_meta=exc_meta,
            call_func=init,
            call_kwargs=init_call_kwargs,
            exclude_from_exc_msg=target_scenario.get("exclude_from_exc_msg"),
        )
        return

    init_result = init(**init_call_kwargs)  # pylint: disable=assignment-from-no-return
    expected_health_calls = target_scenario.get("expected_health_calls", preflight_calls)
    expected_call_count_map = {
        CallKey.CONNECT_RESOURCE_MANAGER: 1,
        CallKey.GET_RESOURCE_PROVIDERS: preflight_calls,
        CallKey.GET_CLUSTER: 1,
        CallKey.GET_RESOURCE_HEALTH: expected_health_calls,
        CallKey.DEPLOY_INIT_WHATIF: 1,
        CallKey.DEPLOY_INIT: 1,
    }
    assert_call_map(expected_call_count_map, servgen.call_map)
    assert_init_displays(spy_work_displays, target_scenario)
    assert_cluster_prechecks(mock_prechecks, target_scenario)
    assert_health_sleep(mocked_sleep, target_scenario, expected_health_calls)

    # TODO - @digimaun
    if target_scenario["no_progress"]:
        assert init_result is None


def assert_init_displays(spy_work_displays: Dict[str, Mock], target_scenario: dict):
    # TODO
    pass


def assert_init_deployment_body(body_str: str, target_scenario: dict):
    assert body_str
    body = json.loads(body_str)

    mode = body["properties"]["mode"]
    assert mode == "Incremental"

    template = body["properties"]["template"]
    for key in EXPECTED_EXTENSION_RESOURCE_KEYS:
        assert template["resources"][key]
    assert len(template["resources"]) == len(EXPECTED_EXTENSION_RESOURCE_KEYS)

    parameters = body["properties"]["parameters"]
    assert parameters["clusterName"]["value"] == target_scenario["cluster"]["name"]

    expected_trust_config = {"source": "SelfSigned"}
    if target_scenario["trust"]["userTrust"]:
        expected_trust_config = {"source": "CustomerManaged"}
    assert parameters["trustConfig"]["value"] == expected_trust_config


def assert_cluster_prechecks(mock_prechecks: Dict[str, Mock], target_scenario: dict):
    check_cluster = target_scenario.get("check_cluster")

    mock_validate_prechecks = mock_prechecks["validate_cluster_prechecks"]
    mock_check_k8s_version = mock_prechecks["check_k8s_version"]
    mock_check_nodes = mock_prechecks["check_nodes"]
    mock_check_storage_classes = mock_prechecks["check_storage_classes"]

    assert mock_validate_prechecks.call_count == (1 if check_cluster else 0)
    assert mock_check_k8s_version.call_count == (1 if check_cluster else 0)
    assert mock_check_nodes.call_count == (1 if check_cluster else 0)
    assert mock_check_storage_classes.call_count == 0


@pytest.mark.parametrize(
    "target_scenario",
    [
        build_target_scenario(),
        build_target_scenario(persist_max_size="10Gi"),
        build_target_scenario(persist_max_size="10Gi", persist_pvc_sc="default"),
        build_target_scenario(
            persist_pvc_sc="default",
            raises=ExceptionMeta(
                exc_type=InvalidArgumentValueError,
                exc_msg="Provide a persist max size value to enable and customize broker disk persistence.",
            ),
            omit_http_methods=OMIT_ALL_METHODS,
        ),
        build_target_scenario(
            persist_max_size="10Gi",
            persist_mode=["retain=All", "stateStore=None"],
        ),
        build_target_scenario(instance_features=["connectors.settings.preview=Enabled"]),
        build_target_scenario(
            instance={
                "name": generate_random_string(),
                "description": generate_random_string(),
                "namespace": generate_random_string(),
                "tags": {generate_random_string(): generate_random_string()},
            },
            dataflow={"profileInstances": randint(1, 10)},
        ),
        build_target_scenario(
            cluster_properties={"connectivityStatus": "Disconnected"},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="connectivityStatus is not Connected.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            extension_config_settings={
                EXTENSION_TYPE_CM: {
                    "properties": {
                        "extensionType": EXTENSION_TYPE_CM,
                        "provisioningState": "Failed",
                    }
                },
                EXTENSION_TYPE_SSC: {
                    "properties": {
                        "extensionType": EXTENSION_TYPE_SSC,
                        "provisioningState": "Failed",
                    }
                },
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "Foundational service(s) with non-successful provisioning state detected on the cluster:\n\n",
                    EXTENSION_TYPE_SSC,
                    EXTENSION_TYPE_CM,
                    "\n\nInstance deployment will not continue. Please run 'az iot ops init'.",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            omit_extension_types=frozenset([EXTENSION_TYPE_SSC]),
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=(
                    "Foundational service(s) not detected on the cluster:\n\n"
                    f"{EXTENSION_TYPE_SSC}"
                    "\n\nInstance deployment will not continue. Please run 'az iot ops init'."
                ),
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            omit_extension_types=frozenset([EXTENSION_TYPE_CM]),
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=(
                    "Cluster was enabled with user-managed trust configuration, --trust-settings "
                    "arguments are required to create an instance on this cluster."
                ),
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            omit_extension_types=frozenset([EXTENSION_TYPE_CM]),
            trust={
                "settings": [
                    "configMapName=example-bundle",
                    "configMapKey=trust-bundle.pem",
                    "issuerKind=Issuer",
                    "issuerName=selfsigned-issuer",
                ]
            },
        ),
        build_target_scenario(
            trust={
                "settings": [
                    "configMapName=example-bundle",
                    "configMapKey=trust-bundle.pem",
                    "issuerKind=Issuer",
                    "issuerName=selfsigned-issuer",
                ]
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="Cluster was enabled with system cert-manager, "
                "trust settings (--trust-settings) are not applicable to this cluster.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            omit_extension_types=frozenset([EXTENSION_TYPE_CM]),
            trust={
                "settings": [
                    "configMapName=example-bundle",
                    "configMapKey=trust-bundle.pem",
                    "issuerKind=Issuer",
                ]
            },
            raises=ExceptionMeta(
                exc_type=InvalidArgumentValueError,
                exc_msg="issuerName is a required trust setting/key.",
            ),
            omit_http_methods=OMIT_ALL_METHODS,
        ),
        build_target_scenario(
            apiControl={CallKey.PUT_SCHEMA_REGISTRY_RA: {"code": 400, "body": {"status": "Failed"}}},
            warnings=[(0, "Role assignment failed with:\n\nOperation returned an invalid status 'Bad Request'")],
        ),
        build_target_scenario(
            apiControl={
                CallKey.GET_EXISTING_DEPLOYMENTS: {"code": 200, "body": {"data": [{"name": "location-12345"}]}}
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="IoT Operations is detected on the cluster.",
            ),
            omit_http_methods=frozenset([responses.PUT]),
        ),
        build_target_scenario(
            adrNamespace={
                "id": generate_resource_id(
                    resource_group_name=generate_random_string(),
                    resource_provider="microsoft.deviceregistry",
                    resource_path="/namespaces/mynamespace",
                ),
            },
        ),
        build_target_scenario(
            apiControl={CallKey.GET_ADR_NAMESPACE: RESOURCE_NOT_FOUND_ERROR},
            raises=ExceptionMeta(
                exc_type=AzureResponseError,
                exc_msg="The Resource was not found.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            apiControl={CallKey.GET_SCHEMA_REGISTRY: RESOURCE_NOT_FOUND_ERROR},
            raises=ExceptionMeta(
                exc_type=AzureResponseError,
                exc_msg="The Resource was not found.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            skip_sr_ra=True,
        ),
        build_target_scenario(
            custom_sr_role_id=ROLE_DEF_FORMAT_STR.format(
                subscription_id=ZEROED_SUBSCRIPTION,
                role_id=generate_random_string(),
            ),
        ),
        # Basic unavailable scenario for create flow
        build_target_scenario(
            health_checks_max=1,
            apiControl={CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_BASIC},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="is currently unavailable",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with full details in create flow
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "title": "Service Degradation",
                            "summary": "Backend services are impacted.",
                            "reasonType": "PlatformInitiated",
                            "context": "Platform",
                            "resolutionETA": "2026-01-15T12:00:00Z",
                            "recommendedActions": [
                                {
                                    "action": "Wait for <action>automatic recovery</action>.",
                                    "actionUrl": "https://status.azure.com",
                                },
                            ],
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Status: Service Degradation",
                    "Expected Resolution: 2026-01-15T12:00:00Z",
                    "Wait for automatic recovery.",
                    "https://status.azure.com",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with non-platform context in create flow - no resolutionETA
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "summary": "Customer-initiated action required.",
                            "reasonType": "CustomerInitiated",
                            "context": "Customer",
                            "resolutionETA": "2026-01-15T12:00:00Z",
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Customer-initiated action required.",
                ],
            ),
            exclude_from_exc_msg=["Expected Resolution:"],
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            no_preflight=True,
        ),
        # Unavailable with minimal info - only summary
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "summary": "Cluster unavailable.",
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Cluster unavailable.",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Unavailable with empty recommendedActions array - should not show "Recommended Actions:" section
        build_target_scenario(
            health_checks_max=1,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: {
                    "code": 200,
                    "body": {
                        "properties": {
                            "availabilityState": "Unavailable",
                            "summary": "Cluster is down.",
                            "recommendedActions": [],
                        }
                    },
                }
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "Cluster is down.",
                ],
            ),
            exclude_from_exc_msg=["Recommended Actions:"],
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        build_target_scenario(
            cluster_properties={"provisioningState": "Failed"},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="provisioningState is not Succeeded.",
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Retry recovery in create flow: unavailable then available
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_AVAILABLE,
                ],
            },
            expected_health_calls=3,
        ),
        # health_checks_max=0 skips health check in create flow
        build_target_scenario(
            health_checks_max=0,
            expected_health_calls=0,
        ),
        # ResourceHealth RP registration failure - health check skipped gracefully in create flow
        build_target_scenario(
            providerNamespace={
                "value": [
                    {"namespace": ns, "registrationState": "Registered"} for ns in RP_NAMESPACE_SET
                ] + [{"namespace": HEALTH_PROVIDER, "registrationState": "NotRegistered"}]
            },
            expected_health_calls=0,
        ),
        # API error mid-retry in create flow: unavailable then 403 - should proceed
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    AUTHZ_FAILURE,
                ],
            },
            expected_health_calls=2,
        ),
        # All retries exhausted at default max (4) in create flow - blocks deployment
        build_target_scenario(
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: HEALTH_UNAVAILABLE_BASIC,
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "is currently unavailable",
                    "The cluster is experiencing issues.",
                    "PlatformInitiated",
                ],
            ),
            omit_http_methods=OMIT_WRITE_METHODS,
        ),
        # Custom health_checks_interval with retry recovery in create flow
        build_target_scenario(
            health_checks_interval=10,
            apiControl={
                CallKey.GET_RESOURCE_HEALTH: [
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_UNAVAILABLE_BASIC,
                    HEALTH_AVAILABLE,
                ],
            },
            expected_health_calls=3,
        ),
        build_target_scenario(
            extension_config_settings={
                EXTENSION_TYPE_OPS: {
                    "id": generate_random_string(),
                    "properties": {
                        "extensionType": EXTENSION_TYPE_OPS,
                        "provisioningState": PROVISIONING_STATE_SUCCESS,
                        "configurationSettings": {},
                    },
                    "identity": {},
                },
            },
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg="Unable to determine the IoT Operations system-managed identity principal Id.",
            ),
        ),
        build_target_scenario(
            apiControl={CallKey.CREATE_CUSTOM_LOCATION: UNAUTHORIZED_NAMESPACE_ERROR},
            raises=ExceptionMeta(
                exc_type=ValidationError,
                exc_msg=[
                    "Custom Locations Error:",
                    "The namespace is not authorized for custom locations.",
                    "[IoT Ops explanation]",
                    "The arc custom locations feature was not enabled",
                    "The arc custom locations feature was not enabled with the correct OID",
                ],
            ),
        ),
    ],
)
def test_iot_ops_create(
    mocked_cmd: Mock,
    mocked_responses: responses,
    mocked_sleep: Mock,
    mocked_confirm: Mock,
    mocked_logger: Mock,
    mocked_feature_keys: Mock,
    spy_work_displays: Dict[str, Mock],
    target_scenario: Dict[str, Union[bool, dict]],
):
    servgen = ServiceGenerator(scenario=target_scenario, mocked_responses=mocked_responses, action="create")
    from azext_edge.edge.commands_edge import create_instance

    create_call_kwargs = {
        "cmd": mocked_cmd,
        "cluster_name": target_scenario["cluster"]["name"],
        "resource_group_name": target_scenario["resourceGroup"],
        "instance_name": target_scenario["instance"]["name"],
        "schema_registry_resource_id": target_scenario["schemaRegistry"]["id"],
        "adr_namespace_resource_id": target_scenario["adrNamespace"]["id"],
    }
    if target_scenario["instance"]["namespace"]:
        create_call_kwargs["cluster_namespace"] = target_scenario["instance"]["namespace"]
    if target_scenario["instance"]["description"]:
        create_call_kwargs["instance_description"] = target_scenario["instance"]["description"]
    if target_scenario["instance"]["tags"]:
        create_call_kwargs["tags"] = target_scenario["instance"]["tags"]
    if target_scenario["cluster"]["location"]:
        create_call_kwargs["location"] = target_scenario["cluster"]["location"]
    if target_scenario["customLocation"]["name"]:
        create_call_kwargs["custom_location_name"] = target_scenario["customLocation"]["name"]
    if target_scenario["dataflow"]["profileInstances"]:
        create_call_kwargs["dataflow_profile_instances"] = target_scenario["dataflow"]["profileInstances"]
    if target_scenario["trust"]["settings"]:
        create_call_kwargs["trust_settings"] = target_scenario["trust"]["settings"]

    instance_features = target_scenario.get("instance_features")
    if instance_features:
        create_call_kwargs["instance_features"] = instance_features

    for key in ["no_progress", "no_preflight"]:
        if target_scenario.get(key):
            create_call_kwargs[key] = target_scenario[key]

    for key in ["health_checks_max", "health_checks_interval"]:
        if key in target_scenario:
            create_call_kwargs[key] = target_scenario[key]

    preflight_calls = int(not bool(target_scenario.get("no_preflight")))

    # TODO: Simplify existing arg plumbing to this style for simplification
    for key in ["persist_max_size", "persist_pvc_sc", "persist_mode"]:
        if key in target_scenario:
            create_call_kwargs[key] = target_scenario[key]

    skip_sr_ra = target_scenario.get("skip_sr_ra")
    sr_ra_calls = int(not bool(skip_sr_ra))
    create_call_kwargs["skip_sr_ra"] = skip_sr_ra

    custom_sr_role_id = target_scenario.get("custom_sr_role_id")
    if custom_sr_role_id:
        create_call_kwargs["custom_sr_role_id"] = custom_sr_role_id

    exc_meta: Optional[ExceptionMeta] = target_scenario.get("raises")
    if exc_meta:
        assert_exception(
            expected_exc_meta=exc_meta,
            call_func=create_instance,
            call_kwargs=create_call_kwargs,
            exclude_from_exc_msg=target_scenario.get("exclude_from_exc_msg"),
        )
        return

    create_result = create_instance(**create_call_kwargs)  # pylint: disable=assignment-from-no-return

    expected_health_calls = target_scenario.get("expected_health_calls", preflight_calls)
    expected_call_count_map = {
        CallKey.CONNECT_RESOURCE_MANAGER: 1,
        CallKey.GET_RESOURCE_PROVIDERS: preflight_calls,
        CallKey.GET_CLUSTER: 1,
        CallKey.GET_RESOURCE_HEALTH: expected_health_calls,
        CallKey.GET_SCHEMA_REGISTRY: 1,
        CallKey.GET_ADR_NAMESPACE: 1,
        CallKey.GET_CLUSTER_EXTENSIONS: 2,
        CallKey.GET_EXISTING_DEPLOYMENTS: 1,
        CallKey.GET_SCHEMA_REGISTRY_RA: sr_ra_calls,
        CallKey.PUT_SCHEMA_REGISTRY_RA: sr_ra_calls,
        CallKey.CREATE_CUSTOM_LOCATION: 2,
        CallKey.DEPLOY_CREATE_EXT: 1,
        CallKey.DEPLOY_CREATE_INSTANCE: 1,
        CallKey.DEPLOY_CREATE_RESOURCES: 1,
    }
    assert_call_map(expected_call_count_map, servgen.call_map)
    assert_create_displays(spy_work_displays, target_scenario)
    assert_logger(mocked_logger, target_scenario)
    assert_health_sleep(mocked_sleep, target_scenario, expected_health_calls)

    # TODO - @digimaun
    if target_scenario["no_progress"]:
        assert create_result is None


@pytest.mark.parametrize(
    "target_scenario",
    [
        build_target_scenario(instance_features=["connectors.settings.preview=Enabled"]),
    ],
)
def test_iot_ops_create_block_feature_config(
    mocked_cmd: Mock,
    mocker,
    mocked_responses: responses,
    mocked_sleep: Mock,
    mocked_confirm: Mock,
    spy_work_displays: Dict[str, Mock],
    target_scenario: Dict[str, Union[bool, dict]],
):
    from azext_edge.edge.commands_edge import create_instance

    create_call_kwargs = {
        "cmd": mocked_cmd,
        "cluster_name": target_scenario["cluster"]["name"],
        "resource_group_name": target_scenario["resourceGroup"],
        "instance_name": target_scenario["instance"]["name"],
        "schema_registry_resource_id": target_scenario["schemaRegistry"]["id"],
        "adr_namespace_resource_id": target_scenario["adrNamespace"]["id"],
        "instance_features": target_scenario["instance_features"],
    }

    with pytest.raises(InvalidArgumentValueError) as exc:
        create_instance(**create_call_kwargs)
    exc_msg = str(exc.value)
    assert "Supported feature keys:" in exc_msg
    assert "opcua.mode" in exc_msg


@pytest.mark.parametrize(
    "instance_features, expected_features, conflict_mode",
    [
        (None, ["opcua.mode=Disabled"], None),
        (["opcua.mode=Disabled"], ["opcua.mode=Disabled"], None),
        (["opcua.mode=Stable"], ["opcua.mode=Disabled"], "Stable"),
        (["opcua.mode=Preview"], ["opcua.mode=Disabled"], "Preview"),
    ],
)
def test_apply_essentials_sku(mocker, instance_features, expected_features, conflict_mode):
    from azext_edge.edge.commands_edge import _apply_essentials_sku

    mocked_logger = mocker.patch("azext_edge.edge.commands_edge.logger", autospec=True)
    assert _apply_essentials_sku(instance_features) == expected_features
    warnings = [call.args for call in mocked_logger.warning.call_args_list]

    if conflict_mode:
        assert warnings[0][1] == conflict_mode
        assert "will use opcua.mode=Disabled" in warnings[0][0]
    else:
        assert not warnings


def assert_logger(mocked_logger: Mock, target_scenario: dict):
    expected_warnings: List[Tuple[int, str]] = target_scenario.get("warnings", [])
    warning_calls: List[Mock] = mocked_logger.warning.mock_calls
    for w in expected_warnings:
        assert w[1] in warning_calls[w[0]].args[0]


def assert_create_displays(spy_work_displays: Dict[str, Mock], target_scenario: dict):
    expected_steps = []
    if not target_scenario.get("no_preflight"):
        expected_steps.extend([WorkStepKey.REG_RP, WorkStepKey.ENUMERATE_PRE_FLIGHT])
    expected_steps.extend([WorkStepKey.DEPLOY_INSTANCE, WorkStepKey.DEPLOY_RESOURCES])
    complete_step = spy_work_displays["complete_step"]
    assert [
        call.kwargs["completed_step"] for call in complete_step.call_args_list
    ] == expected_steps
    work_manager = complete_step.call_args.args[0]
    assert set(work_manager._completed_steps) == set(expected_steps)


def get_expected_keys_for(phase: InstancePhase) -> Tuple[set[str], set[str]]:
    ext_keys = {"cluster", "aioExtension"}
    instance_keys = ext_keys.union({"customLocation", "aioInstance"})
    resource_keys = set(EXPECTED_INSTANCE_RESOURCE_KEYS)
    if phase == InstancePhase.EXT:
        return ext_keys, {}
    if phase == InstancePhase.INSTANCE:
        return instance_keys, ext_keys.union({"customLocation"})
    if phase == InstancePhase.RESOURCES:
        return resource_keys, ext_keys.union(instance_keys)


def assert_instance_deployment_body(body_str: str, target_scenario: dict, phase: InstancePhase):
    assert body_str
    body = json.loads(body_str)

    mode = body["properties"]["mode"]
    assert mode == "Incremental"

    template = body["properties"]["template"]

    expected_keys, readonly_keys = get_expected_keys_for(phase=phase)
    for key in expected_keys:
        assert template["resources"][key]
    assert len(template["resources"]) == len(expected_keys)

    if readonly_keys:
        for key in readonly_keys:
            assert template["resources"][key]["existing"]
            for rkey in template["resources"][key]:
                assert rkey in {"type", "apiVersion", "name", "scope", "condition", "existing"}

    parameters = body["properties"]["parameters"]
    assert parameters["clusterName"]["value"] == target_scenario["cluster"]["name"]
    assert parameters["clusterNamespace"]["value"] == target_scenario["instance"]["namespace"] or DEFAULT_NAMESPACE
    assert (
        parameters["clusterLocation"]["value"] == target_scenario["location"] or target_scenario["cluster"]["location"]
    )

    cl_extension_ids = set(
        [
            ext["id"]
            for ext in target_scenario["cluster"]["extensions"]["value"]
            if ext["properties"]["extensionType"] in [EXTENSION_TYPE_SSC]
        ]
    )
    assert set(parameters["clExtensionIds"]["value"]) == cl_extension_ids
    assert parameters["schemaRegistryId"]["value"] == target_scenario["schemaRegistry"]["id"]
    assert parameters["adrNamespaceId"]["value"] == target_scenario["adrNamespace"]["id"]
    assert parameters["aioInstanceName"]["value"] == target_scenario["instance"]["name"].lower()

    # TODO - eventually delete.
    assert "deployResourceSyncRules" not in parameters
    assert "kubernetesDistro" not in parameters
    assert "containerRuntimeSocket" not in parameters

    expected_profile_instances = target_scenario.get("dataflow", {}).get("profileInstances") or 1
    assert parameters["defaultDataflowInstanceCount"]["value"] == expected_profile_instances

    broker_config = {
        "frontendReplicas": 2,
        "frontendWorkers": 2,
        "backendRedundancyFactor": 2,
        "backendWorkers": 2,
        "backendPartitions": 2,
        "memoryProfile": "Medium",
    }
    persistence = {}
    if "persist_max_size" in target_scenario:
        persistence = {
            "maxSize": target_scenario["persist_max_size"],
            "retain": {
                "mode": "Custom",
                "retainSettings": {
                    "dynamic": {"mode": "Enabled"},
                },
            },
            "stateStore": {"mode": "Custom", "stateStoreSettings": {"dynamic": {"mode": "Enabled"}}},
            "subscriberQueue": {"mode": "Custom", "subscriberQueueSettings": {"dynamic": {"mode": "Enabled"}}},
        }
    if "persist_pvc_sc" in target_scenario:
        persistence["persistentVolumeClaimSpec"] = {
            "storageClassName": target_scenario["persist_pvc_sc"],
            "accessModes": ["ReadWriteOncePod"],
        }
    if "persist_mode" in target_scenario:
        for kvp in target_scenario["persist_mode"]:
            key, value = kvp.split("=")
            persistence[key] = {"mode": value}

    if persistence:
        broker_config["persistence"] = persistence

    # @digimaun - this asserts defaults. brokerConfig should be primarily tested in targets unit tests.
    assert parameters["brokerConfig"] == {"value": broker_config}
    expected_trust_config = {"source": "SelfSigned"}
    if target_scenario["trust"]["settings"]:
        assembled_settings = assemble_nargs_to_dict(target_scenario["trust"]["settings"])
        expected_trust_config = {"source": "CustomerManaged", "settings": assembled_settings}
    assert parameters["trustConfig"]["value"] == expected_trust_config

    instance_name: str = target_scenario["instance"]["name"]
    instance_name_lowered = instance_name.lower()
    resources = template["resources"]

    if phase in [InstancePhase.INSTANCE]:
        assert resources["aioInstance"]["name"] == instance_name_lowered
        if target_scenario["instance"]["description"]:
            assert resources["aioInstance"]["properties"]["description"] == target_scenario["instance"]["description"]
        if target_scenario["instance"]["tags"]:
            assert resources["aioInstance"]["tags"] == target_scenario["instance"]["tags"]
        instance_features = target_scenario.get("instance_features")
        assert resources["aioInstance"]["properties"]["features"] == "[parameters('features')]"
        if instance_features:
            assert parameters["features"]["value"]
        else:
            assert "features" not in parameters

    if phase in [InstancePhase.RESOURCES]:
        assert resources["broker"]["name"] == f"{instance_name_lowered}/{DEFAULT_BROKER}"
        assert resources["brokerAuthn"]["name"] == f"{instance_name_lowered}/{DEFAULT_BROKER}/{DEFAULT_BROKER_AUTHN}"
        expected_listener = f"{instance_name_lowered}/{DEFAULT_BROKER}/{DEFAULT_BROKER_LISTENER}"
        assert resources["brokerListener"]["name"] == expected_listener
        assert resources["dataflowProfile"]["name"] == f"{instance_name_lowered}/{DEFAULT_DATAFLOW_PROFILE}"
        assert resources["dataflowEndpoint"]["name"] == f"{instance_name_lowered}/{DEFAULT_DATAFLOW_ENDPOINT}"
        assert resources["artifactRegistryEndpoint"]["name"] == f"{instance_name_lowered}/{DEFAULT_ARTIFACT_REGISTRY}"
        expected_opcua_template = ConnectorTemplates.default_opcua_template_name(instance_name_lowered)
        assert resources["opcUaConnectorTemplate"]["name"] == f"{instance_name_lowered}/{expected_opcua_template}"
