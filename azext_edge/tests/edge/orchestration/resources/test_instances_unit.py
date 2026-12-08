# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------


import json
import re
from copy import deepcopy
from typing import Optional
from unittest.mock import Mock

import pytest
import responses
from azure.cli.core.azclierror import InvalidArgumentValueError, ValidationError
from azure.core.exceptions import HttpResponseError, ServiceRequestError

from azext_edge.edge.commands_edge import (
    instance_identity_assign,
    list_instances,
    show_instance,
    update_instance,
)
from azext_edge.edge.commands_secretsync import secretsync_disable, secretsync_enable
from azext_edge.edge.providers.orchestration.common import (
    AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
    OPCUA_CONNECTOR_TEMPLATE_NAME_PREFIX,
    IdentityUsageType,
)
from azext_edge.edge.providers.orchestration.resources import Instances
from azext_edge.edge.providers.orchestration.resources.connector_templates import ConnectorTemplates
from azext_edge.edge.providers.orchestration.runtime_profiles import RuntimeChannel
from azext_edge.edge.providers.orchestration.resources.instances import (
    KEYVAULT_ROLE_ID_READER,
    KEYVAULT_ROLE_ID_SECRETS_USER,
    SERVICE_ACCOUNT_DATAFLOW,
    SERVICE_ACCOUNT_EDGE_REGISTRY,
    SERVICE_ACCOUNT_SCHEMA,
    SERVICE_ACCOUNT_SECRETSYNC,
    SERVICE_ACCOUNT_WASM,
    SPC_RESOURCE_TYPE,
    get_fc_name,
    get_spc_name,
    parse_feature_kvp_nargs,
)
from azext_edge.edge.util.machinery import scoped_semver_import
from ....generators import (
    generate_random_string,
    generate_resource_id,
    generate_role_def_id,
    generate_uuid,
)
from .conftest import (
    ARG_ENDPOINT,
    BASE_URL,
    ZEROED_SUBSCRIPTION,
    append_role_assignment_endpoint,
    echo_callback,
    get_base_endpoint,
    get_mock_resource,
    get_resource_id,
)
from .test_clusters_unit import get_cluster_url, get_federated_creds_url
from .test_custom_locations_unit import (
    get_custom_location_endpoint,
    get_mock_custom_location_record,
)
from .test_secretsync_spcs_unit import get_mock_spc_record, get_spc_endpoint
from .test_secretsyncs_unit import get_mock_secretsync_record, get_secretsync_endpoint

CONNECTED_CLUSTER_RP = "Microsoft.Kubernetes"
KEYVAULT_RP = "Microsoft.KeyVault"
KEYVAULT_API_VERSION = "2022-07-01"
UAMI_RP = "Microsoft.ManagedIdentity"
UAMI_API_VERSION = "2023-01-31"


@pytest.fixture
def mocked_get_tenant_id(mocker):
    yield mocker.patch(
        "azext_edge.edge.providers.orchestration.resources.instances.get_tenant_id",
        return_value=generate_random_string(),
    )


@pytest.fixture(autouse=True)
def mocked_resolve_oidc_issuer(mocker):
    yield mocker.patch(
        "azext_edge.edge.providers.orchestration.resources.instances.resolve_oidc_issuer",
        autospec=True,
        side_effect=lambda arm_issuer, **_: (arm_issuer, False),
    )


@pytest.fixture
def mocked_ga_runtime_context(mocker):
    yield mocker.patch.object(
        Instances,
        "get_runtime_context",
        return_value=Mock(identity=Mock(channel=RuntimeChannel.STABLE, version="1.5.90")),
    )


def get_instance_endpoint(
    resource_group_name: Optional[str] = None, instance_name: Optional[str] = None, **kwargs: dict
) -> str:
    resource_path = "/instances"
    if instance_name:
        resource_path += f"/{instance_name}"
    return get_base_endpoint(resource_group_name=resource_group_name, resource_path=resource_path, **kwargs)


# TODO: Find out where this and related KV collateral belongs
def get_kv_endpoint(resource_group_name: Optional[str] = None, kv_name: Optional[str] = None) -> str:
    resource_path = "/keyvaults"
    if kv_name:
        resource_path += f"/{kv_name}"
    return get_base_endpoint(
        resource_group_name=resource_group_name,
        resource_path=resource_path,
        resource_provider=KEYVAULT_RP,
        api_version=KEYVAULT_API_VERSION,
    )


# TODO: Find out where this and related UAMI collateral belongs
def get_uami_endpoint(resource_group_name: Optional[str] = None, uami_name: Optional[str] = None) -> str:
    resource_path = "/userAssignedIdentities"
    if uami_name:
        resource_path += f"/{uami_name}"
    return get_base_endpoint(
        resource_group_name=resource_group_name,
        resource_path=resource_path,
        resource_provider=UAMI_RP,
        api_version=UAMI_API_VERSION,
    )


def get_uami_id_map(resource_group_name: str) -> dict:
    return {
        f"/subscriptions/{ZEROED_SUBSCRIPTION}/resourceGroups/{resource_group_name}"
        f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{generate_random_string()}": {
            "clientId": generate_random_string(),
            "principalId": generate_random_string(),
        }
    }


def get_mock_instance_record(
    name: str,
    resource_group_name: str,
    description: Optional[str] = None,
    tags: Optional[dict] = None,
    features: Optional[dict] = None,
    cl_name: Optional[str] = None,
    schema_registry_name: Optional[str] = None,
    adr_namespace_name: Optional[str] = None,
    default_spc_name: Optional[str] = None,
    version: Optional[str] = None,
    identity_map: Optional[dict] = None,
    default_spc_resource_id: Optional[str] = None,
) -> dict:
    semver = scoped_semver_import()
    properties = {
        "provisioningState": "Succeeded",
        "schemaRegistryRef": {
            "resourceId": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.DeviceRegistry",
                resource_path=f"/schemaRegistries/{schema_registry_name or 'myschemaregistry'}",
            )
        },
        "version": version or "1.1.15",
    }
    if semver.parse(properties["version"]) >= semver.parse("1.2.0"):
        properties["adrNamespaceRef"] = {
            "resourceId": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.DeviceRegistry",
                resource_path=f"/namespaces/{adr_namespace_name or 'myadrnamespace'}",
            )
        }
        properties["defaultSecretProviderClassRef"] = {
            "resourceId": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.SecretSyncController",
                resource_path=f"/azureKeyVaultSecretProviderClasses/{default_spc_name or 'myspc'}",
            )
        }

    if description:
        properties["description"] = description
    if features:
        properties["features"] = features
    if default_spc_resource_id:
        properties["defaultSecretProviderClassRef"] = {"resourceId": default_spc_resource_id}

    kwargs = {}
    if cl_name:
        kwargs["custom_location_name"] = cl_name
    if identity_map:
        kwargs["identity"] = {
            "type": "UserAssigned",
            "userAssignedIdentities": identity_map,
        }

    return get_mock_resource(
        name=name,
        resource_path=f"/instances/{name}",
        properties=properties,
        resource_group_name=resource_group_name,
        tags=tags,
        **kwargs,
    )


def get_mock_cl_record(name: str, resource_group_name: str) -> dict:
    resource = get_mock_resource(
        name=name,
        properties={
            "hostResourceId": get_resource_id(
                resource_path="/connectedClusters/mycluster",
                resource_group_name=resource_group_name,
                resource_provider=CONNECTED_CLUSTER_RP,
            ),
            "namespace": "azure-iot-operations",
            "displayName": generate_random_string(),
            "provisioningState": "Succeeded",
            "clusterExtensionIds": [
                generate_random_string(),
                generate_random_string(),
            ],
            "authentication": {},
        },
        resource_group_name=resource_group_name,
    )
    resource.pop("extendedLocation")
    resource.pop("systemData")
    resource.pop("resourceGroup")
    return resource


@pytest.mark.parametrize("version", ["1.5.30", "1.6.0-preview.40"])
def test_instance_write_read_does_not_discover_runtime(mocker, mocked_cmd, mocked_responses, version):
    name, resource_group = "instance", "rg"
    record = get_mock_instance_record(name, resource_group, version=version)
    record["properties"]["retainedConfiguration"] = {"values": ["custom"]}
    record["identity"] = {"type": "None"}
    endpoint = get_instance_endpoint(resource_group, name, api_version="2026-10-01")
    mocked_responses.add(responses.GET, endpoint, json=record)
    discovery = mocker.patch.object(
        Instances, "get_runtime_context", side_effect=HttpResponseError("AuthorizationFailed: discovery forbidden"),
    )

    assert Instances(mocked_cmd)._get_instance_for_write(name, resource_group) == record
    discovery.assert_not_called()
    assert len(mocked_responses.calls) == 1
    assert mocked_responses.calls[0].request.url == endpoint


def test_instance_show(mocked_cmd, mocked_responses: responses):
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()

    mock_instance_record = get_mock_instance_record(name=instance_name, resource_group_name=resource_group_name)
    mocked_responses.add(
        method=responses.GET,
        url=get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name),
        json=mock_instance_record,
        status=200,
        content_type="application/json",
    )

    result = show_instance(cmd=mocked_cmd, instance_name=instance_name, resource_group_name=resource_group_name)

    assert result == mock_instance_record
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize("operation", ["show", "update"])
@pytest.mark.parametrize("discovery_error", [
    ValidationError("Expected exactly one AIO extension on the associated connected cluster."),
    ValidationError("The custom location is not associated with the AIO extension."),
    ValidationError("Unable to determine installed AIO version: extension currentVersion is missing."),
    ValidationError("AIO runtime '1.6.0-preview.8' on train 'integration' has no supported runtime profile mapping."),
    HttpResponseError("AuthorizationFailed: cluster read forbidden"),
    HttpResponseError("ResourceNotFound: connected cluster not found"),
])
def test_instance_discovery_failure_does_not_block_ordinary_operations(
    mocker, mocked_cmd, mocked_responses, caplog, operation, discovery_error,
):
    name, resource_group = "instance", "rg"
    record = get_mock_instance_record(name, resource_group)
    mocked_responses.add(responses.GET, get_instance_endpoint(resource_group, name), json=record)
    discovery = mocker.patch.object(Instances, "get_runtime_context", side_effect=discovery_error)

    if operation == "show":
        with caplog.at_level("DEBUG"):
            assert show_instance(mocked_cmd, name, resource_group) == record
        assert not [record for record in caplog.records if record.levelname in {"WARNING", "ERROR", "CRITICAL"}]
    else:
        expected = deepcopy(record)
        expected["tags"] = {"updated": "yes"}
        expected["properties"]["description"] = "Updated description"
        mocked_responses.add_callback(
            responses.PUT, get_instance_endpoint(resource_group, name), callback=echo_callback,
        )
        assert update_instance(
            mocked_cmd, name, resource_group, tags=expected["tags"],
            instance_description="Updated description", wait_sec=0,
        ) == expected
        assert mocked_responses.calls[-1].request.method == "PUT"
        assert json.loads(mocked_responses.calls[-1].request.body) == expected
    discovery.assert_not_called()
    assert len(mocked_responses.calls) == (1 if operation == "show" else 2)
    assert mocked_responses.calls[0].request.method == "GET"


@pytest.mark.parametrize("status", [403, 404, 500])
def test_instance_show_does_not_hide_instance_read_errors(mocked_cmd, mocked_responses, caplog, status):
    name, resource_group = "instance", "rg"
    endpoint = get_instance_endpoint(resource_group, name)
    mocked_responses.add(
        responses.GET, endpoint, status=status, json={"error": {"code": "ReadFailed", "message": "Read failed"}},
    )

    with pytest.raises(HttpResponseError) as caught:
        show_instance(mocked_cmd, name, resource_group)
    assert caught.value.status_code == status
    assert "Returning the instance" not in caplog.text
    assert all(call.request.method == "GET" for call in mocked_responses.calls)


@pytest.mark.parametrize("operation", ["show", "update"])
@pytest.mark.parametrize("version", ["1.5.30", "1.6.0-preview.40"])
def test_ga_instance_api_preserves_response_fields(mocker, mocked_cmd, mocked_responses, operation, version):
    name, resource_group = "preview-instance", "preview-rg"
    record = get_mock_instance_record(name, resource_group, version=version)
    record["properties"]["retainedConfiguration"] = {"retained": ["value"]}
    record["properties"]["previewOnlyProperty"] = {"enabled": True}
    discovery = mocker.patch.object(
        Instances, "get_runtime_context", side_effect=HttpResponseError("AuthorizationFailed: discovery forbidden"),
    )
    if operation == "show":
        record["properties"]["provisioningState"] = "Failed"
    endpoint = get_instance_endpoint(resource_group, name, api_version="2026-10-01")
    mocked_responses.add(responses.GET, endpoint, json=record)
    expected = deepcopy(record)
    if operation == "update":
        expected["tags"] = {"updated": "yes"}
        expected["properties"]["description"] = "Updated description"
        mocked_responses.add_callback(responses.PUT, endpoint, callback=echo_callback)
        result = update_instance(
            mocked_cmd, name, resource_group, tags=expected["tags"],
            instance_description="Updated description", wait_sec=0,
        )
        writes = [call.request for call in mocked_responses.calls if call.request.method != "GET"]
        assert len(writes) == 1
        assert json.loads(writes[0].body) == expected
        assert writes[0].url == endpoint
    else:
        result = show_instance(mocked_cmd, name, resource_group)
        assert all(call.request.method == "GET" for call in mocked_responses.calls)
    assert result == expected
    discovery.assert_not_called()
    assert len(mocked_responses.calls) == (1 if operation == "show" else 2)


@pytest.mark.parametrize("operation", [
    "add_mi_user_assigned", "remove_mi_user_assigned", "enable_secretsync", "disable_secretsync",
])
@pytest.mark.parametrize("train,version,api_version", [
    ("stable", "1.5.30", "2026-10-01"),
    ("integration", "1.6.0-preview.40", "2026-10-01"),
])
def test_instance_workflow_preserves_runtime_fields(
    mocker, mocked_cmd, mocked_responses, mocked_get_tenant_id, operation, train, version, api_version,
):
    name, resource_group = "runtime-instance", "runtime-rg"
    identity_id = generate_resource_id(
        resource_group_name=resource_group, resource_provider=UAMI_RP, resource_path="/userAssignedIdentities/identity",
    )
    existing_id = identity_id if operation == "remove_mi_user_assigned" else f"{identity_id}-existing"
    spc = get_mock_spc_record(name="spc", resource_group_name=resource_group)
    initial = get_mock_instance_record(
        name, resource_group, identity_map={existing_id: {}}, default_spc_resource_id=f"{spc['id']}-old",
    )
    initial["properties"]["version"] = version
    initial["properties"]["retainedConfiguration"] = {"values": ["custom"]}
    if train == "integration":
        initial["properties"]["previewOnlyProperty"] = {"retained": ["value"]}
    initial_endpoint = get_instance_endpoint(resource_group, name)
    mocked_responses.add(responses.GET, initial_endpoint, json=initial)
    selected = deepcopy(initial)
    selected_endpoint = get_instance_endpoint(resource_group, name, api_version=api_version)
    mocked_responses.add_callback(responses.PUT, selected_endpoint, callback=echo_callback)

    instances = Instances(mocked_cmd)
    discovery = mocker.patch.object(
        instances, "get_runtime_context", side_effect=HttpResponseError("AuthorizationFailed: discovery forbidden"),
    )
    mocker.patch.object(instances, "get_associated_cl", return_value=get_mock_cl_record("location", resource_group))
    resource_map = mocker.patch.object(instances, "get_resource_map").return_value
    resource_map.connected_cluster.resource = {"name": "cluster", "location": "westus2"}
    resource_map.connected_cluster.get_cl_resources_by_type.return_value = {}
    mocker.patch.object(instances, "_ensure_oidc_issuer", return_value="https://issuer.example/cluster")
    federate = mocker.patch.object(instances, "federate_msi")
    unfederate = mocker.patch.object(instances, "unfederate_msi")
    mocker.patch.object(instances, "_attempt_keyvault_role_assignments")
    if operation in {"add_mi_user_assigned", "enable_secretsync"}:
        mocked_responses.add(
            responses.GET, get_uami_endpoint(resource_group, "identity"),
            json={"properties": {"clientId": generate_uuid(), "principalId": generate_uuid()}},
        )
    keyvault_id = generate_resource_id(
        resource_group_name=resource_group, resource_provider=KEYVAULT_RP, resource_path="/keyvaults/vault",
    )
    if operation == "enable_secretsync":
        mocked_responses.add(responses.GET, get_kv_endpoint(resource_group, "vault"), json={})
        mocked_responses.add(responses.PUT, get_spc_endpoint(resource_group, "spc"), json=spc)
    operation_kwargs = {
        "add_mi_user_assigned": {"mi_user_assigned": identity_id, "usage_type": IdentityUsageType.DATAFLOW.value},
        "remove_mi_user_assigned": {"mi_user_assigned": identity_id, "federated_credential_name": "credential"},
        "enable_secretsync": {"mi_user_assigned": identity_id, "keyvault_resource_id": keyvault_id, "spc_name": "spc"},
        "disable_secretsync": {"confirm_yes": True},
    }
    result = getattr(instances, operation)(
        name=name, resource_group_name=resource_group, wait_sec=0, **operation_kwargs[operation],
    )
    expected = deepcopy(selected)
    if operation == "add_mi_user_assigned":
        expected["identity"]["userAssignedIdentities"][identity_id] = {}
    elif operation == "remove_mi_user_assigned":
        expected["identity"] = {"type": "None", "userAssignedIdentities": {}}
    elif operation == "enable_secretsync":
        expected["properties"]["defaultSecretProviderClassRef"] = {"resourceId": spc["id"]}
    else:
        del expected["properties"]["defaultSecretProviderClassRef"]
    writes = [call.request for call in mocked_responses.calls
              if call.request.method == "PUT" and "/instances/" in call.request.url]
    assert len(writes) == 1
    assert writes[0].url == selected_endpoint
    assert json.loads(writes[0].body) == expected
    assert instances.iotops_api_version == api_version
    if operation in {"add_mi_user_assigned", "remove_mi_user_assigned"}:
        assert result == expected
    elif operation == "enable_secretsync":
        assert result == spc
    else:
        assert result is None
    reads = [call.request.url for call in mocked_responses.calls
             if call.request.method == "GET" and "/instances/" in call.request.url]
    assert reads == [initial_endpoint]
    discovery.assert_not_called()
    assert not any(call.request.method == "PATCH" for call in mocked_responses.calls)
    if operation in {"add_mi_user_assigned", "enable_secretsync"}:
        federate.assert_called_once()
    if operation == "remove_mi_user_assigned":
        unfederate.assert_called_once()


@pytest.mark.parametrize("operation", [
    "add_mi_user_assigned", "remove_mi_user_assigned", "enable_secretsync", "disable_secretsync",
])
@pytest.mark.parametrize("status", [403, 404, 500])
def test_instance_workflow_api_failure_prevents_writes(mocker, mocked_cmd, mocked_responses, operation, status):
    name, resource_group = "preview-instance", "preview-rg"
    mocked_responses.add(
        responses.GET, get_instance_endpoint(resource_group, name), status=status,
        json={"error": {"code": "ReadFailed", "message": "Instance read failed"}},
    )
    instances = Instances(mocked_cmd)
    side_effects = [mocker.patch.object(instances, method) for method in (
        "federate_msi", "unfederate_msi", "_attempt_keyvault_role_assignments", "_ensure_oidc_issuer",
    )]
    identity_id = generate_resource_id(
        resource_group_name=resource_group, resource_provider=UAMI_RP, resource_path="/userAssignedIdentities/identity",
    )
    operation_kwargs = {
        "add_mi_user_assigned": {"mi_user_assigned": identity_id, "usage_type": IdentityUsageType.DATAFLOW.value},
        "remove_mi_user_assigned": {"mi_user_assigned": identity_id, "federated_credential_name": "credential"},
        "enable_secretsync": {
            "mi_user_assigned": identity_id,
            "keyvault_resource_id": generate_resource_id(
                resource_group_name=resource_group, resource_provider=KEYVAULT_RP, resource_path="/vaults/vault",
            ),
        },
        "disable_secretsync": {"confirm_yes": True},
    }
    with pytest.raises(HttpResponseError) as caught:
        getattr(instances, operation)(name=name, resource_group_name=resource_group, **operation_kwargs[operation])
    assert caught.value.status_code == status
    assert all(call.request.method == "GET" for call in mocked_responses.calls)
    for side_effect in side_effects:
        side_effect.assert_not_called()


def mock_runtime_discovery(
    mocked_responses, instance, version="1.1.15", train="stable", connectivity="Connected",
    extension_state="Succeeded", extension_statuses=None,
):
    """Serve associated live ARM records; discovery/eligibility itself remains unmocked."""
    from ..test_upgrade2_unit import get_cluster_endpoint, get_cluster_extensions_endpoint
    from azext_edge.edge.providers.orchestration.common import EXTENSION_TYPE_OPS

    resource_group = instance["id"].split("/")[4]
    custom_location = get_mock_cl_record("location", resource_group)
    custom_location["id"] = instance["extendedLocation"]["name"]
    cluster_id = custom_location["properties"]["hostResourceId"]
    extension_id = f"{cluster_id}/providers/Microsoft.KubernetesConfiguration/extensions/aio"
    custom_location["properties"]["clusterExtensionIds"] = [extension_id]
    mocked_responses.add(
        responses.GET, f"{BASE_URL}{custom_location['id']}", json=custom_location,
    )
    mocked_responses.add(
        responses.GET, get_cluster_endpoint(resource_group),
        json={"id": cluster_id, "properties": {"connectivityStatus": connectivity}},
    )
    mocked_responses.add(
        responses.GET, get_cluster_extensions_endpoint(resource_group),
        json={"value": [{"id": extension_id, "properties": {
            "extensionType": EXTENSION_TYPE_OPS, "version": version, "currentVersion": version,
            "releaseTrain": train, "provisioningState": extension_state, "statuses": extension_statuses or [],
        }}]},
    )


@pytest.mark.parametrize("unready", ["offline", "failed_instance", "updating_extension", "extension_error"])
@pytest.mark.parametrize("enable_opcua", [False, True])
def test_metadata_update_allows_unready_runtime_but_opcua_enable_does_not(
    mocked_cmd, mocked_responses, unready, enable_opcua,
):
    name, resource_group = "instance", "rg"
    record = get_mock_instance_record(name, resource_group)
    if unready == "failed_instance":
        record["properties"]["provisioningState"] = "Failed"
    if enable_opcua:
        mock_runtime_discovery(
            mocked_responses, record,
            connectivity="Offline" if unready == "offline" else "Connected",
            extension_state="Updating" if unready == "updating_extension" else "Succeeded",
            extension_statuses=[{"level": "Error", "message": "Extension error"}]
            if unready == "extension_error" else None,
        )
    endpoint = get_instance_endpoint(resource_group, name)
    mocked_responses.add(responses.GET, endpoint, json=record)
    if enable_opcua:
        with pytest.raises(ValidationError, match="runtime is not ready"):
            update_instance(mocked_cmd, name, resource_group, instance_features=["opcua.mode=Stable"])
        assert all(call.request.method == "GET" for call in mocked_responses.calls)
    else:
        mocked_responses.add(responses.PUT, endpoint, json=record)
        update_instance(
            mocked_cmd, name, resource_group, tags={"updated": "yes"},
            instance_description="Updated description", wait_sec=0,
        )
        writes = [call.request for call in mocked_responses.calls if call.request.method == "PUT"]
        assert len(writes) == 1
        assert json.loads(writes[0].body)["tags"] == {"updated": "yes"}


def test_instance_get_resource_map(mocker, mocked_cmd, mocked_responses: responses):
    cl_name = generate_random_string()
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()

    mock_instance_record = get_mock_instance_record(name=instance_name, resource_group_name=resource_group_name)
    mock_cl_record = get_mock_cl_record(name=cl_name, resource_group_name=resource_group_name)

    mocked_responses.add(
        method=responses.GET,
        url=f"{BASE_URL}{mock_instance_record['extendedLocation']['name']}",
        json=mock_cl_record,
        status=200,
        content_type="application/json",
    )

    host_resource_id: str = mock_cl_record["properties"]["hostResourceId"]
    host_resource_parts = host_resource_id.split("/")

    instances = Instances(mocked_cmd)
    resource_map = instances.get_resource_map(mock_instance_record)
    assert resource_map.subscription_id == host_resource_parts[2]

    assert resource_map.connected_cluster.subscription_id == host_resource_parts[2]
    assert resource_map.connected_cluster.resource_group_name == host_resource_parts[4]
    assert resource_map.connected_cluster.cluster_name == host_resource_parts[-1]
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize(
    "resource_group_name",
    [None, generate_random_string()],
)
@pytest.mark.parametrize(
    "records",
    [0, 2],
)
def test_instance_list(mocked_cmd, mocked_responses: responses, resource_group_name: str, records: int):
    # If no resource_group_name, oh well
    mock_instance_records = {
        "value": [
            get_mock_instance_record(name=generate_random_string(), resource_group_name=resource_group_name)
            for _ in range(records)
        ]
    }

    mocked_responses.add(
        method=responses.GET,
        url=get_instance_endpoint(resource_group_name=resource_group_name),
        json=mock_instance_records,
        status=200,
        content_type="application/json",
    )

    result = list(list_instances(cmd=mocked_cmd, resource_group_name=resource_group_name))

    assert result == mock_instance_records["value"]
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize(
    "description",
    [None, generate_random_string()],
)
@pytest.mark.parametrize(
    "tags",
    [None, {"a": "b", "c": "d"}, {}],
)
@pytest.mark.parametrize(
    "features_scenario",
    [
        {},
        {
            "inputs": ["connectors.settings.preview=Enabled"],
            "expected": {"connectors": {"settings": {"preview": "Enabled"}}},
        },
        {
            "inputs": ["connectors.settings.preview=Disabled"],
            "expected": {"connectors": {"settings": {"preview": "Disabled"}}},
        },
        {
            "inputs": ["connectors.settings.preview=Enabled", "connectors.settings.preview=Enabled"],
            "expected": {"connectors": {"settings": {"preview": "Enabled"}}},
        },
        {
            "inputs": ["connectors.settings.preview=Enabled", "connectors.settings.preview=Disabled"],
            "expected": {"connectors": {"settings": {"preview": "Disabled"}}},
        },
        {
            "inputs": ["connectors.settings.preview=Enabled", "connectors.settings.preview=Disabled"],
            "expected": {
                "connectors": {"settings": {"preview": "Disabled"}},
                "mqttBroker": {"settings": {"preview": "Enabled"}},
            },
            "initialState": {"mqttBroker": {"settings": {"preview": "Enabled"}}},
        },
        {
            "inputs": ["connectors.settings.preview=Enabled"],
            "initialState": {"connectors": {"mode": "Stable", "settings": {"other": "Enabled"}}},
            "expected": {"connectors": {
                "mode": "Stable", "settings": {"other": "Enabled", "preview": "Enabled"},
            }},
        },
    ],
)
def test_instance_update(
    mocked_cmd,
    mocked_responses: responses,
    description: Optional[str],
    tags: Optional[dict],
    features_scenario: Optional[dict],
    mocked_feature_keys: Mock,
):
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)

    tags_only = tags is not None and description is None and features_scenario.get("inputs") is None
    initial_feat_state = features_scenario.get("initialState")
    initial_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        features=initial_feat_state,
    )
    if not tags_only:
        mocked_responses.add(
            method=responses.GET,
            url=instance_endpoint,
            json=initial_record,
            status=200,
            content_type="application/json",
        )
    updated_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        description=description,
        tags=tags,
        features=features_scenario.get("expected"),
    )
    mocked_responses.add(
        method=responses.PATCH if tags_only else responses.PUT,
        url=instance_endpoint,
        json=updated_record,
        status=200,
        content_type="application/json",
    )

    result = update_instance(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        tags=tags,
        instance_features=features_scenario.get("inputs"),
        instance_description=description,
        wait_sec=0,
    )
    assert len(mocked_responses.calls) == (1 if tags_only else 2)

    method = "PATCH" if tags_only else "PUT"
    update_request = json.loads(next(c.request.body for c in mocked_responses.calls if c.request.method == method))
    if description:
        assert update_request["properties"]["description"] == description

    if tags or tags == {}:
        assert update_request["tags"] == tags

    if features_scenario:
        assert update_request["properties"]["features"] == features_scenario["expected"]

    assert update_request == ({"tags": tags} if tags_only else updated_record)
    assert result == updated_record


@pytest.mark.parametrize("property_changes", [
    {"description": "Updated description"},
    {"description": ""},
    {"features": ["opcua.mode=Disabled"]},
    {"features": []},
    {"adr_namespace_resource_id": "/namespace"},
    {"spc_resource_id": "/spc"},
])
@pytest.mark.parametrize("version", ["1.5.30", "1.6.0-preview.40"])
def test_tags_with_properties_uses_put_without_discovery(
    mocker, mocked_cmd, mocked_responses, property_changes, version,
):
    instances = Instances(mocked_cmd)
    record = get_mock_instance_record("instance", "rg", version=version)
    record["properties"]["retainedConfiguration"] = {"values": ["custom"]}
    endpoint = get_instance_endpoint("rg", "instance", api_version="2026-10-01")
    mocked_responses.add(responses.GET, endpoint, json=record)
    mocked_responses.add_callback(responses.PUT, endpoint, callback=echo_callback)
    discovery = mocker.patch.object(
        instances, "get_runtime_context", side_effect=HttpResponseError("AuthorizationFailed: discovery forbidden"),
    )
    patch = mocker.patch.object(instances.iotops_mgmt_client.instance, "update")

    result = instances.update("instance", "rg", tags={}, wait_sec=0, **property_changes)

    expected = deepcopy(record)
    expected["tags"] = {}
    if "description" in property_changes:
        expected["properties"]["description"] = property_changes["description"]
    if property_changes.get("features"):
        expected["properties"]["features"] = {"opcua": {"mode": "Disabled"}}
    if property_changes.get("adr_namespace_resource_id"):
        expected["properties"]["adrNamespaceRef"] = {"resourceId": property_changes["adr_namespace_resource_id"]}
    if property_changes.get("spc_resource_id"):
        expected["properties"]["defaultSecretProviderClassRef"] = {"resourceId": property_changes["spc_resource_id"]}
    assert result == expected
    assert len(mocked_responses.calls) == 2
    assert mocked_responses.calls[-1].request.method == "PUT"
    assert json.loads(mocked_responses.calls[-1].request.body) == expected
    discovery.assert_not_called()
    patch.assert_not_called()


@pytest.mark.parametrize("tags", [{"updated": "yes"}, {}])
@pytest.mark.parametrize("version", ["1.4.112", "1.6.0-preview.22"])
def test_tags_only_update_patches_without_discovery(mocker, mocked_cmd, mocked_responses, tags, version):
    name, resource_group = "instance", "rg"
    record = get_mock_instance_record(name, resource_group, tags=tags)
    record["properties"]["version"] = version
    record["properties"]["previewOnlyProperty"] = {"retained": ["value"]}
    mocked_responses.add(responses.PATCH, get_instance_endpoint(resource_group, name), json=record)
    show = mocker.patch.object(Instances, "show", side_effect=AssertionError("Unexpected instance read"))
    discovery = mocker.patch.object(
        Instances, "get_runtime_context", side_effect=AssertionError("Unexpected discovery"),
    )
    put = mocker.patch.object(Instances, "_update", side_effect=AssertionError("Unexpected PUT"))

    result = update_instance(mocked_cmd, name, resource_group, tags=tags, no_status=True)

    assert result == record
    assert len(mocked_responses.calls) == 1
    request = mocked_responses.calls[0].request
    assert request.method == "PATCH"
    assert json.loads(request.body) == {"tags": tags}
    assert request.headers["CommandName"] == "iot ops update"
    show.assert_not_called()
    discovery.assert_not_called()
    put.assert_not_called()


@pytest.mark.parametrize("status", [400, 403, 404, 409, 500])
def test_tags_only_update_propagates_patch_errors(mocked_cmd, mocked_responses, status):
    mocked_responses.add(
        responses.PATCH, get_instance_endpoint("rg", "instance"), status=status,
        json={"error": {"code": "PatchFailed", "message": "Tags PATCH failed"}},
    )
    with pytest.raises(HttpResponseError) as caught:
        update_instance(mocked_cmd, "instance", "rg", tags={"updated": "yes"}, no_status=True)
    assert caught.value.status_code == status
    assert all(call.request.method == "PATCH" for call in mocked_responses.calls)


@pytest.mark.parametrize(
    "features_scenario",
    [
        {
            "inputs": ["connectors.settings.preview=Enabled"],
        },
    ],
)
def test_instance_update_block_feature_config(
    mocked_cmd,
    mocked_responses: responses,
    features_scenario: Optional[dict],
):
    """Verify that feature keys not in COMPAT_FEAT_KEY_SET are blocked during update."""
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()

    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    initial_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=initial_record,
        status=200,
        content_type="application/json",
    )

    with pytest.raises(InvalidArgumentValueError) as exc:
        update_instance(
            cmd=mocked_cmd,
            instance_name=instance_name,
            resource_group_name=resource_group_name,
            instance_features=features_scenario.get("inputs"),
        )
    exc_str = str(exc.value)
    assert "Supported feature keys:" in exc_str
    assert "opcua.mode" in exc_str


@pytest.mark.parametrize(
    "feature_scenario",
    [
        {"case": "No input handled."},
        {
            "case": "Single valid input handled.",
            "inputs": ["mqttBroker.mode=Stable"],
            "expected": {"mqttBroker": {"mode": "Stable"}},
        },
        {
            "case": "Multiple valid input for single component handled.",
            "inputs": ["mqttBroker.mode=Stable", "mqttBroker.settings.setting1=Enabled"],
            "expected": {"mqttBroker": {"mode": "Stable", "settings": {"setting1": "Enabled"}}},
        },
        {
            "case": "Multiple valid input for multiple components handled.",
            "inputs": ["mqttBroker.settings.setting1=Enabled", "adr.settings.setting1=Enabled"],
            "expected": {
                "mqttBroker": {"settings": {"setting1": "Enabled"}},
                "adr": {"settings": {"setting1": "Enabled"}},
            },
        },
        {
            "case": "Multiple valid input of distinct keys for multiple components handled.",
            "inputs": [
                "mqttBroker.mode=Preview",
                "mqttBroker.settings.setting1=Enabled",
                "adr.settings.setting1=Enabled",
            ],
            "expected": {
                "mqttBroker": {"mode": "Preview", "settings": {"setting1": "Enabled"}},
                "adr": {"settings": {"setting1": "Enabled"}},
            },
        },
        {
            "case": "Single invalid input.",
            "inputs": ["mqttBroker.settings.setting1=True"],
            "errors": [
                "mqttBroker.settings.setting1 has an invalid value.",
            ],
        },
        {
            "case": "Multiple invalid input with distinct reasons.",
            "inputs": ["mqttBroker.mode=True", "adr.settings.setting1=False", "adr.config.name=value"],
            "errors": [
                "mqttBroker.mode has an invalid value.",
                "adr.settings.setting1 has an invalid value.",
                "adr.config.name is invalid.",
            ],
        },
        {
            "case": "Mix of valid and invalid input to exercise only errors being raised.",
            "inputs": ["mqttBroker.settings.setting1=True", "adr.settings.setting1=Enabled", "adr.config.name=value"],
            "errors": ["mqttBroker.settings.setting1 has an invalid value.", "adr.config.name is invalid."],
        },
        {
            "case": "Strict mode constrains keys.",
            "inputs": ["connectors.settings.preview=Enabled"],
            "expected": {
                "connectors": {"settings": {"preview": "Enabled"}},
            },
            "strict": True,
        },
        {
            "case": "Strict mode constrains keys. Variant.",
            "inputs": ["connectors.settings.preview=Enabled", "connectors.settings.preview=Enabled"],
            "expected": {
                "connectors": {"settings": {"preview": "Enabled"}},
            },
            "strict": True,
        },
        {
            "case": "Strict mode constrains keys. Raise error on non-conformance.",
            "inputs": ["mqttBroker.settings.setting1=True", "adr.settings.setting1=Enabled"],
            "errors": ["Supported feature keys: connectors.settings.preview"],
            "strict": True,
        },
    ],
)
def test_parse_feature_kvp_nargs(feature_scenario: Optional[dict], mocked_feature_keys: Mock):
    kwargs = {}
    strict = feature_scenario.get("strict")
    if strict:
        kwargs["strict"] = True

    errors = feature_scenario.get("errors", [])
    if errors:
        with pytest.raises(InvalidArgumentValueError) as exc:
            parse_feature_kvp_nargs(features=feature_scenario.get("inputs"), **kwargs)
        exc_str = str(exc.value)
        for e in errors:
            assert e in exc_str
        assert len(errors) == len(exc_str.split("\n")), f"Test error count mismatch:\n{exc_str}"
        return

    result = parse_feature_kvp_nargs(features=feature_scenario.get("inputs"), **kwargs)
    assert result == feature_scenario.get("expected", {}), f"Expectation failure for: {feature_scenario.get('case')}"


@pytest.mark.parametrize(
    "features_scenario",
    [
        {
            "inputs": ["opcua.mode=Stable"],
            "expected": {"opcua": {"mode": "Stable"}},
        },
        {
            "inputs": ["opcua.mode=Disabled"],
            "expected": {"opcua": {"mode": "Disabled"}},
        },
        {
            "inputs": ["opcua.mode=Stable"],
            "expected": {
                "opcua": {"mode": "Stable"},
                "mqttBroker": {"settings": {"preview": "Enabled"}},
            },
            "initialState": {"mqttBroker": {"settings": {"preview": "Enabled"}}},
        },
        {
            "inputs": ["opcua.mode=Stable"],
            "expected": {"opcua": {"mode": "Stable"}},
            "initialState": {"opcua": {"mode": "Disabled"}},
        },
        {
            "inputs": ["opcua.mode=Enabled"],
            "errors": ["opcua.mode has an invalid value."],
        },
        {
            "inputs": ["mcp.mode=Preview"],
            "expected": {"mcp": {"mode": "Preview"}},
        },
        {
            "inputs": ["mcp.mode=Disabled"],
            "expected": {
                "mcp": {"mode": "Disabled"},
                "mqttBroker": {"settings": {"preview": "Enabled"}},
            },
            "initialState": {"mqttBroker": {"settings": {"preview": "Enabled"}}},
        },
        {
            "inputs": ["mcp.mode=Stable"],
            "errors": ["mcp.mode has an invalid value."],
        },
    ],
)
def test_instance_update_feature_mode(
    mocked_cmd,
    mocked_responses: responses,
    features_scenario: dict,
):
    """Verify supported feature modes work through update against the real COMPAT_FEAT_KEY_SET."""
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)

    initial_feat_state = features_scenario.get("initialState")
    initial_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        features=initial_feat_state,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=initial_record,
        status=200,
        content_type="application/json",
    )

    errors = features_scenario.get("errors", [])
    if errors:
        with pytest.raises(InvalidArgumentValueError) as exc:
            update_instance(
                cmd=mocked_cmd,
                instance_name=instance_name,
                resource_group_name=resource_group_name,
                instance_features=features_scenario["inputs"],
            )
        exc_str = str(exc.value)
        for e in errors:
            assert e in exc_str
        return

    updated_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        features=features_scenario["expected"],
    )
    mocked_responses.add(
        method=responses.PUT,
        url=instance_endpoint,
        json=updated_record,
        status=200,
        content_type="application/json",
    )

    # Enabling OPC UA triggers a backfill: list existing templates, create the default if absent.
    new_opcua_mode = features_scenario["expected"].get("opcua", {}).get("mode")
    expects_backfill = new_opcua_mode not in (None, "Disabled")
    if expects_backfill:
        mock_runtime_discovery(mocked_responses, initial_record)
        base_url = instance_endpoint.split("?")[0]
        list_re = re.compile(re.escape(base_url) + r"/akriConnectorTemplates(\?|$)")
        mocked_responses.add(
            method=responses.GET,
            url=list_re,
            json={"value": []},
            status=200,
            content_type="application/json",
        )
        create_re = re.compile(re.escape(base_url) + r"/akriConnectorTemplates/[^/?]+")
        mocked_responses.add(
            method=responses.PUT,
            url=create_re,
            json={
                "name": "azureiotoperationsconnectorforopcua-abcd",
                "properties": {"provisioningState": "Succeeded"},
            },
            status=200,
            content_type="application/json",
        )

    result = update_instance(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        instance_features=features_scenario["inputs"],
        wait_sec=0,
    )

    update_request = json.loads(next(c.request.body for c in mocked_responses.calls if c.request.method == "PUT"))
    assert update_request["properties"]["features"] == features_scenario["expected"]
    assert result == updated_record

    if expects_backfill:
        put_paths = [c.request.url for c in mocked_responses.calls if c.request.method == "PUT"]
        assert any("/akriConnectorTemplates/" in p for p in put_paths), "expected connector template backfill PUT"
    else:
        assert len(mocked_responses.calls) == 2


# Placeholder for a Bicep-named template; resolved to a perturbed derived default inside the test.
BICEP_NAMED_SENTINEL = "<bicep-named>"


@pytest.mark.parametrize(
    "existing_templates, expects_create, expected_create_name",
    [
        # No template present -> create the default.
        ([], True, None),
        # Succeeded default template -> left untouched (no overwrite of customizations).
        (
            [{"name": "azureiotoperationsconnectorforopcua-abcd", "properties": {"provisioningState": "Succeeded"}}],
            False,
            None,
        ),
        # Bicep-named template (prefix + uniqueString suffix), Succeeded -> not duplicated.
        # BICEP_NAMED_SENTINEL is replaced at run time with a suffix guaranteed to differ from the
        # CLI-derived default so the case keeps covering the distinct Bicep-named path.
        (
            [{"name": BICEP_NAMED_SENTINEL, "properties": {"provisioningState": "Succeeded"}}],
            False,
            None,
        ),
        # Failed template -> repaired under its existing name.
        (
            [{"name": "azureiotoperationsconnectorforopcua-fail", "properties": {"provisioningState": "Failed"}}],
            True,
            "azureiotoperationsconnectorforopcua-fail",
        ),
        # Only a non-adopt (custom) template exists -> the default is still created.
        ([{"name": "my-custom-opcua", "properties": {"provisioningState": "Succeeded"}}], True, None),
    ],
)
def test_instance_update_opcua_backfill(
    mocked_cmd,
    mocked_responses: responses,
    existing_templates: list,
    expects_create: bool,
    expected_create_name: Optional[str],
):
    """Re-enabling OPC UA reuses the existence check: a Succeeded or Bicep-named template is left
    untouched, a Failed one is repaired under its existing name, and only a missing default is
    created."""
    mocked_responses.assert_all_requests_are_fired = False
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    base_url = instance_endpoint.split("?")[0]

    initial_record = get_mock_instance_record(
        name=instance_name, resource_group_name=resource_group_name, features={"opcua": {"mode": "Disabled"}}
    )
    mock_runtime_discovery(mocked_responses, initial_record)
    mocked_responses.add(method=responses.GET, url=instance_endpoint, json=initial_record, status=200)
    updated_record = get_mock_instance_record(
        name=instance_name, resource_group_name=resource_group_name, features={"opcua": {"mode": "Stable"}}
    )
    mocked_responses.add(method=responses.PUT, url=instance_endpoint, json=updated_record, status=200)

    # A Bicep-provisioned template adopts via the prefix but carries a uniqueString suffix distinct
    # from the CLI-derived default; perturb the derived name so the two never collide.
    default_name = ConnectorTemplates.default_opcua_template_name(instance_name)
    bicep_name = f"{default_name[:-1]}{'0' if default_name[-1] != '0' else '1'}"
    assert bicep_name != default_name and bicep_name.startswith(OPCUA_CONNECTOR_TEMPLATE_NAME_PREFIX)
    existing_templates = [
        {**t, "name": bicep_name} if t["name"] == BICEP_NAMED_SENTINEL else t for t in existing_templates
    ]

    list_re = re.compile(re.escape(base_url) + r"/akriConnectorTemplates(\?|$)")
    mocked_responses.add(method=responses.GET, url=list_re, json={"value": existing_templates}, status=200)

    created = {}

    def create_cb(request):
        created["name"] = request.path_url.split("?")[0].split("/")[-1]
        body = json.loads(request.body)
        body["properties"] = {**body.get("properties", {}), "provisioningState": "Succeeded"}
        return (200, {"content-type": "application/json"}, json.dumps(body))

    create_re = re.compile(re.escape(base_url) + r"/akriConnectorTemplates/[^/?]+")
    mocked_responses.add_callback(method=responses.PUT, url=create_re, callback=create_cb)

    update_instance(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        instance_features=["opcua.mode=Stable"],
        wait_sec=0,
    )

    template_puts = [
        c for c in mocked_responses.calls if c.request.method == "PUT" and "/akriConnectorTemplates/" in c.request.url
    ]
    if expects_create:
        assert template_puts, "expected the default connector template to be created"
        if expected_create_name:
            assert created["name"] == expected_create_name
        else:
            assert created["name"].startswith("azureiotoperationsconnectorforopcua-")
    else:
        assert not template_puts, "connector template must not be created or overwritten"
    requests = [call.request for call in mocked_responses.calls]
    list_index = next(i for i, request in enumerate(requests) if list_re.match(request.url))
    first_put = next(i for i, request in enumerate(requests) if request.method == "PUT")
    assert list_index < first_put


def test_instance_update_opcua_backfill_surfaces_list_error(mocked_cmd, mocked_responses: responses):
    """A template-list failure rejects re-enable before the instance or its children are written."""
    instance_name = generate_random_string()
    resource_group_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    base_url = instance_endpoint.split("?")[0]

    initial_record = get_mock_instance_record(
        name=instance_name, resource_group_name=resource_group_name, features={"opcua": {"mode": "Disabled"}}
    )
    mock_runtime_discovery(mocked_responses, initial_record)
    mocked_responses.add(method=responses.GET, url=instance_endpoint, json=initial_record, status=200)

    list_re = re.compile(re.escape(base_url) + r"/akriConnectorTemplates(\?|$)")
    mocked_responses.add(
        method=responses.GET, url=list_re, json={"error": {"code": "Internal", "message": "boom"}}, status=500
    )

    with pytest.raises(HttpResponseError):
        update_instance(
            cmd=mocked_cmd,
            instance_name=instance_name,
            resource_group_name=resource_group_name,
            instance_features=["opcua.mode=Stable"],
            wait_sec=0,
        )
    assert all(call.request.method == "GET" for call in mocked_responses.calls)


@pytest.mark.parametrize(
    "spc_name",
    [None, generate_random_string()],
)
@pytest.mark.parametrize(
    "skip_role_assignments",
    [None, True],
)
@pytest.mark.parametrize(
    "use_self_hosted_issuer",
    [None, True],
)
@pytest.mark.parametrize(
    "custom_role_id",
    [
        None,
        "/custom/role/id",
    ],
)
@pytest.mark.parametrize(
    "tags",
    [None, {generate_random_string(): generate_random_string(), generate_random_string(): generate_random_string()}],
)
def test_secretsync_enable(
    mocked_cmd,
    mocked_responses: responses,
    mocked_ga_runtime_context,
    spc_name: Optional[str],
    skip_role_assignments: Optional[bool],
    use_self_hosted_issuer: Optional[bool],
    custom_role_id: Optional[str],
    tags: Optional[dict],
    mocked_get_tenant_id: Mock,
    mocked_resolve_oidc_issuer: Mock,
):
    oidc_issuer_def = {
        "oidcIssuerProfile": {
            "enabled": True,
            "selfHostedIssuerUrl": "https://localhost.selfHostedIssuer",
            "issuerUrl": "https://localhost.systemIssuer",
        },
        "securityProfile": {"workloadIdentity": {"enabled": True}},
    }

    resource_group_name = generate_random_string()

    # Instance fetch mock
    instance_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    instance_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=instance_record,
        status=200,
        content_type="application/json",
    )

    # KV fetch mock
    kv_name = generate_random_string()
    kv_endpoint = get_kv_endpoint(resource_group_name=resource_group_name, kv_name=kv_name)
    mocked_responses.add(
        method=responses.GET,
        url=kv_endpoint,
        json={},
        status=200,
        content_type="application/json",
    )
    keyvault_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.KeyVault",
        resource_path=f"/keyvaults/{kv_name}",
    )

    # UAMI fetch mock
    uami_name = generate_random_string()
    uami_endpoint = get_uami_endpoint(resource_group_name=resource_group_name, uami_name=uami_name)
    uami_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.ManagedIdentity",
        resource_path=f"/userAssignedIdentities/{uami_name}",
    )
    client_id = generate_uuid()
    principal_id = generate_uuid()
    mocked_responses.add(
        method=responses.GET,
        url=uami_endpoint,
        json={"properties": {"clientId": client_id, "principalId": principal_id}},
        status=200,
        content_type="application/json",
    )

    # Role assignment fetch mock
    # TODO: assert when role assignment exists.
    if not skip_role_assignments:
        ra_get_endpoint = append_role_assignment_endpoint(
            resource_endpoint=kv_endpoint, filter_query=f"principalId eq '{principal_id}'"
        )
        mocked_responses.add(
            method=responses.GET,
            url=ra_get_endpoint,
            json={"value": []},
            status=200,
            content_type="application/json",
        )

        ra_put_endpoint = append_role_assignment_endpoint(resource_endpoint=kv_endpoint, ra_name=".*")
        ra_put = mocked_responses.add(
            method=responses.PUT,
            url=re.compile(ra_put_endpoint),
            json={},
            status=200,
            content_type="application/json",
        )

    # Custom location fetch mock
    cl_endpoint = get_custom_location_endpoint(resource_group_name=resource_group_name, custom_location_name=".*")
    cl_payload = get_mock_custom_location_record(name=generate_random_string(), resource_group_name=resource_group_name)
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cl_endpoint),
        json=cl_payload,
        status=200,
        content_type="application/json",
    )

    # Cluster fetch mock
    cluster_location = generate_random_string()
    cluster_name = generate_random_string()
    cluster_endpoint = get_cluster_url(cluster_rg=".*", cluster_name=".*")
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cluster_endpoint),
        json={
            "id": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.Kubernetes",
                resource_path=f"/connectedClusters/{cluster_name}",
            ),
            "name": cluster_name,
            "properties": {**oidc_issuer_def},
            "location": cluster_location,
        },
        status=200,
        content_type="application/json",
    )

    # Resource Graph POST
    mocked_responses.add(
        method=responses.POST,
        url=ARG_ENDPOINT,
        json={"data": []},
        status=200,
        content_type="application/json",
    )

    # Federation fetch
    # TODO: assert when already federated.
    mocked_responses.add(
        method=responses.GET,
        url=get_federated_creds_url(uami_rg_name=resource_group_name, uami_name=uami_name),
        json={"value": []},
        status=200,
        content_type="application/json",
    )
    # Federation PUT
    if use_self_hosted_issuer:
        oidc_issuer = oidc_issuer_def["oidcIssuerProfile"].get("selfHostedIssuerUrl")
    else:
        oidc_issuer = oidc_issuer_def["oidcIssuerProfile"].get("issuerUrl")

    subject = f"system:serviceaccount:{cl_payload['properties']['namespace']}:{SERVICE_ACCOUNT_SECRETSYNC}"
    federation_capture = mocked_responses.add(
        method=responses.PUT,
        url=get_federated_creds_url(
            uami_rg_name=resource_group_name,
            uami_name=uami_name,
            fc_name=get_fc_name(cluster_name=cluster_name, oidc_issuer=oidc_issuer, subject=subject),
        ),
        json={},
        status=200,
        content_type="application/json",
    )

    # PUT SPC
    spc_name = spc_name or get_spc_name(
        cluster_name=cluster_name,
        resource_group_name=resource_group_name,
        instance_name=instance_name,
    )
    spc_endpoint = get_spc_endpoint(resource_group_name=resource_group_name, spc_name=spc_name)
    spc_payload = get_mock_spc_record(
        name=spc_name,
        resource_group_name=resource_group_name,
        cl_name=cl_payload["name"],
        tags=tags,
    )
    spc_create = mocked_responses.add(
        method=responses.PUT,
        url=spc_endpoint,
        json=spc_payload,
        status=200,
        content_type="application/json",
    )

    # PUT Instance
    instance_put = mocked_responses.add(
        method=responses.PUT,
        url=instance_endpoint,
        json=instance_record,
        status=200,
        content_type="application/json",
    )

    # TODO: assert when already enabled.
    result = secretsync_enable(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        mi_user_assigned=uami_resource_id,
        keyvault_resource_id=keyvault_resource_id,
        spc_name=spc_name,
        skip_role_assignments=skip_role_assignments,
        use_self_hosted_issuer=use_self_hosted_issuer,
        custom_role_id=custom_role_id,
        tags=tags,
        wait_sec=0.1,
    )
    assert result == spc_payload
    mocked_resolve_oidc_issuer.assert_called_once_with(arm_issuer=oidc_issuer)
    spc_create_request = json.loads(spc_create.calls[0].request.body)
    assert spc_create_request["extendedLocation"] == instance_record["extendedLocation"]
    assert spc_create_request["location"] == cluster_location
    assert spc_create_request["properties"]["clientId"] == client_id
    assert spc_create_request["properties"]["keyvaultName"] == kv_name
    assert spc_create_request["properties"]["tenantId"]
    if tags:
        assert spc_create_request["tags"] == tags

    mocked_get_tenant_id.assert_called_once()

    federation_payload: dict = json.loads(federation_capture.calls[0].request.body)
    assert federation_payload["properties"]["subject"] == subject
    assert federation_payload["properties"]["issuer"] == oidc_issuer
    assert federation_payload["properties"]["audiences"] == ["api://AzureADTokenExchange"]

    instance_put_request = json.loads(instance_put.calls[0].request.body)
    assert instance_put_request["properties"]["defaultSecretProviderClassRef"] == {"resourceId": spc_payload["id"]}

    if not skip_role_assignments:
        role_ids = []
        if custom_role_id:
            assert len(ra_put.calls) == 1
            role_ids.append(custom_role_id)
        else:
            assert len(ra_put.calls) == 2
            role_ids.append(generate_role_def_id(role_id=KEYVAULT_ROLE_ID_SECRETS_USER))
            role_ids.append(generate_role_def_id(role_id=KEYVAULT_ROLE_ID_READER))

        for i in range(len(role_ids)):
            ra_put_request = json.loads(ra_put.calls[i].request.body)
            assert ra_put_request["properties"]["roleDefinitionId"] == role_ids[i]
            assert ra_put_request["properties"]["principalId"] == principal_id
            assert ra_put_request["properties"]["principalType"] == "ServicePrincipal"


@pytest.mark.parametrize(
    "scenario",
    [
        "repair",
        "verified_exact_arm",
        "exact",
        "unrelated",
        "fallback",
        "exact_preferred",
    ],
)
def test_secretsync_enable_repairs_existing_fic(
    mocker,
    mocked_resolve_oidc_issuer: Mock,
    scenario: str,
):
    instances = Instances.__new__(Instances)
    instances.resource_client = mocker.Mock()
    instances.msi_mgmt_client = mocker.Mock()
    instances.ssc_mgmt_client = mocker.Mock()
    instances._get_instance_for_write = mocker.Mock()
    instances.get_resource_map = mocker.Mock()
    instances.get_associated_cl = mocker.Mock()
    instances._ensure_oidc_issuer = mocker.Mock()
    instances.federate_msi = mocker.Mock()
    instances.update = mocker.Mock()

    resource_group_name = generate_random_string()
    instance_name = generate_random_string()
    namespace = generate_random_string()
    uami_name = generate_random_string()
    uami_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.ManagedIdentity",
        resource_path=f"/userAssignedIdentities/{uami_name}",
    )
    keyvault_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.KeyVault",
        resource_path=f"/keyvaults/{generate_random_string()}",
    )
    instance = {
        "name": instance_name,
        "extendedLocation": {"name": generate_resource_id(resource_group_name=resource_group_name)},
    }
    instances._get_instance_for_write.return_value = instance
    instances.get_associated_cl.return_value = {"properties": {"namespace": namespace}}
    resource_map = instances.get_resource_map.return_value
    resource_map.connected_cluster.resource = {"name": generate_random_string()}
    resource_map.connected_cluster.get_cl_resources_by_type.return_value = {SPC_RESOURCE_TYPE: [{}]}

    discovery_issuer = "https://issuer.example/cluster"
    slash_issuer = f"{discovery_issuer}/"
    arm_issuer = discovery_issuer if scenario in {"fallback", "verified_exact_arm"} else slash_issuer
    instances._ensure_oidc_issuer.return_value = arm_issuer
    mocked_resolve_oidc_issuer.side_effect = None
    resolved_issuer = arm_issuer if scenario in {"fallback", "verified_exact_arm"} else discovery_issuer
    issuer_verified = scenario != "fallback"
    mocked_resolve_oidc_issuer.return_value = resolved_issuer, issuer_verified

    subject = f"system:serviceaccount:{namespace}:{SERVICE_ACCOUNT_SECRETSYNC}"
    audiences = ["api://AzureADTokenExchange"]
    mismatched_cred = {
        "name": "mismatched-cred",
        "properties": {
            "issuer": slash_issuer,
            "subject": subject,
            "audiences": audiences,
        },
    }
    exact_cred = {
        "name": "exact-cred",
        "properties": {
            "issuer": resolved_issuer,
            "subject": subject,
            "audiences": audiences,
        },
    }
    if scenario == "exact":
        existing_creds = [exact_cred]
    elif scenario == "unrelated":
        mismatched_cred["properties"]["subject"] = f"{subject}-other"
        existing_creds = [mismatched_cred]
    elif scenario == "exact_preferred":
        existing_creds = [mismatched_cred, exact_cred]
    else:
        existing_creds = [mismatched_cred]
    instances.msi_mgmt_client.federated_identity_credentials.list.return_value = existing_creds

    status = mocker.patch(
        "azext_edge.edge.providers.orchestration.resources.instances.console.status"
    ).return_value.__enter__.return_value

    result = instances.enable_secretsync(
        name=instance_name,
        resource_group_name=resource_group_name,
        mi_user_assigned=uami_resource_id,
        keyvault_resource_id=keyvault_resource_id,
        skip_role_assignments=True,
    )

    assert result is None
    mocked_resolve_oidc_issuer.assert_called_once_with(arm_issuer=arm_issuer)
    status.stop.assert_called_once()
    instances.federate_msi.assert_not_called()
    instances.ssc_mgmt_client.azure_key_vault_secret_provider_classes.begin_create_or_update.assert_not_called()
    instances.update.assert_not_called()

    fic_ops = instances.msi_mgmt_client.federated_identity_credentials
    if scenario == "fallback":
        fic_ops.list.assert_not_called()
        fic_ops.create_or_update.assert_not_called()
    elif scenario in {"repair", "verified_exact_arm"}:
        fic_ops.create_or_update.assert_called_once_with(
            resource_group_name=resource_group_name,
            resource_name=uami_name,
            federated_identity_credential_resource_name=mismatched_cred["name"],
            parameters={
                "properties": {
                    "subject": subject,
                    "audiences": audiences,
                    "issuer": resolved_issuer,
                }
            },
        )
    else:
        fic_ops.list.assert_called_once()
        fic_ops.create_or_update.assert_not_called()


@pytest.mark.parametrize("operation", ["list", "update"])
def test_repair_federated_cred_issuer_surfaces_actionable_error(mocker, operation: str):
    instances = Instances.__new__(Instances)
    instances.msi_mgmt_client = mocker.Mock()

    subscription_id = generate_uuid()
    resource_group_name = "rg(prod)"
    uami_name = generate_random_string()
    mi_resource_id_container = mocker.Mock(
        subscription_id=subscription_id,
        resource_group_name=resource_group_name,
        resource_name=uami_name,
    )
    issuer_url = "https://issuer.example/cluster"
    subject = f"system:serviceaccount:{generate_random_string()}:{SERVICE_ACCOUNT_SECRETSYNC}"
    credential_name = generate_random_string()
    fic_ops = instances.msi_mgmt_client.federated_identity_credentials

    if operation == "list":
        fic_ops.list.side_effect = HttpResponseError(message="Permission denied")
    else:
        fic_ops.list.return_value = [
            {
                "name": credential_name,
                "properties": {
                    "issuer": f"{issuer_url}/",
                    "subject": subject,
                    "audiences": ["api://AzureADTokenExchange"],
                },
            }
        ]
        fic_ops.create_or_update.side_effect = HttpResponseError(message="Request failed")

    with pytest.raises(ValidationError) as exc:
        instances._repair_federated_cred_issuer(
            mi_resource_id_container=mi_resource_id_container,
            issuer_url=issuer_url,
            subject=subject,
        )

    message = str(exc.value)
    assert uami_name in message
    assert resource_group_name in message
    assert subscription_id in message
    assert "--resource-group 'rg(prod)'" in message
    if operation == "list":
        assert "Permission denied" in message
        assert "az identity federated-credential list" in message
        fic_ops.create_or_update.assert_not_called()
    else:
        assert "Request failed" in message
        assert credential_name in message
        assert "az identity federated-credential update" in message
        assert f"--issuer '{issuer_url}'" in message


@pytest.mark.parametrize(
    "scenario",
    [
        {
            "description": "No issuer url.",
            "profileDef": {
                "oidcIssuerProfile": {
                    "enabled": True,
                    "selfHostedIssuerUrl": "https://localhost.selfHostedIssuer",
                    "issuerUrl": None,
                },
                "securityProfile": {"workloadIdentity": {"enabled": True}},
            },
            "useSelfHostedIssuer": None,
            "error": "No issuerUrl is available. Check cluster config.",
        },
        {
            "description": "No self hosted issuer url.",
            "profileDef": {
                "oidcIssuerProfile": {
                    "enabled": True,
                    "selfHostedIssuerUrl": None,
                    "issuerUrl": "https://localhost.systemIssuer",
                },
                "securityProfile": {"workloadIdentity": {"enabled": True}},
            },
            "useSelfHostedIssuer": True,
            "error": "No selfHostedIssuerUrl is available. Check cluster config.",
        },
        {
            "description": "OIDC issuer not enabled.",
            "profileDef": {
                "oidcIssuerProfile": {
                    "enabled": False,
                },
                "securityProfile": {"workloadIdentity": {"enabled": True}},
            },
            "useSelfHostedIssuer": None,
            "error": (
                "The connected cluster '{}' is not enabled as an oidc issuer.\n"
                "Please enable with 'az connectedk8s update -n {} -g {} --enable-oidc-issuer'."
            ),
        },
        {
            "description": "Identity federation not enabled.",
            "profileDef": {
                "oidcIssuerProfile": {
                    "enabled": True,
                },
                "securityProfile": {"workloadIdentity": {"enabled": False}},
            },
            "useSelfHostedIssuer": None,
            "error": (
                "The connected cluster '{}' is not enabled for workload identity federation.\n"
                "Please enable with 'az connectedk8s update -n {} -g {} --enable-workload-identity'."
            ),
        },
        {
            "description": "Identity federation not enabled.",
            "profileDef": {
                "oidcIssuerProfile": {
                    "enabled": False,
                },
                "securityProfile": {"workloadIdentity": {"enabled": False}},
            },
            "useSelfHostedIssuer": None,
            "error": (
                "The connected cluster '{}' is not enabled as an oidc issuer or for workload identity federation.\n"
                "Please enable with 'az connectedk8s update -n {} -g {} "
                "--enable-oidc-issuer --enable-workload-identity'."
            ),
        },
    ],
)
def test_secretsync_enable_issuer_error(
    mocked_cmd,
    mocked_responses: responses,
    mocked_ga_runtime_context,
    scenario: dict,
):
    resource_group_name = generate_random_string()

    # Instance fetch mock
    instance_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    instance_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=instance_record,
        status=200,
        content_type="application/json",
    )

    # KV fetch mock
    kv_name = generate_random_string()
    kv_endpoint = get_kv_endpoint(resource_group_name=resource_group_name, kv_name=kv_name)
    mocked_responses.add(
        method=responses.GET,
        url=kv_endpoint,
        json={},
        status=200,
        content_type="application/json",
    )
    keyvault_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.KeyVault",
        resource_path=f"/keyvaults/{kv_name}",
    )

    # UAMI fetch mock
    uami_name = generate_random_string()
    uami_endpoint = get_uami_endpoint(resource_group_name=resource_group_name, uami_name=uami_name)
    uami_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.ManagedIdentity",
        resource_path=f"/userAssignedIdentities/{uami_name}",
    )
    client_id = generate_uuid()
    principal_id = generate_uuid()
    mocked_responses.add(
        method=responses.GET,
        url=uami_endpoint,
        json={"properties": {"clientId": client_id, "principalId": principal_id}},
        status=200,
        content_type="application/json",
    )

    # Custom location fetch mock
    cl_endpoint = get_custom_location_endpoint(resource_group_name=resource_group_name, custom_location_name=".*")
    cl_payload = get_mock_custom_location_record(name=generate_random_string(), resource_group_name=resource_group_name)
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cl_endpoint),
        json=cl_payload,
        status=200,
        content_type="application/json",
    )

    # Cluster fetch mock
    cluster_location = generate_random_string()
    cluster_name = generate_random_string()
    cluster_endpoint = get_cluster_url(cluster_rg=".*", cluster_name=".*")
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cluster_endpoint),
        json={
            "id": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.Kubernetes",
                resource_path=f"/connectedClusters/{cluster_name}",
            ),
            "name": cluster_name,
            "properties": {**scenario["profileDef"]},
            "location": cluster_location,
        },
        status=200,
        content_type="application/json",
    )

    with pytest.raises(ValidationError) as exc:
        secretsync_enable(
            cmd=mocked_cmd,
            instance_name=instance_name,
            resource_group_name=resource_group_name,
            mi_user_assigned=uami_resource_id,
            keyvault_resource_id=keyvault_resource_id,
            skip_role_assignments=True,
            use_self_hosted_issuer=scenario["useSelfHostedIssuer"],
        )
    assert isinstance(exc.value, ValidationError)
    error_str: str = scenario["error"]
    error_str = error_str.format(
        cluster_name,
        cluster_name,
        resource_group_name,
    )
    assert str(exc.value) == error_str


@pytest.mark.parametrize(
    "default_spc_resource_id",
    [None, get_mock_spc_record(resource_group_name="mygroup", name="myspc1")["id"]],
)
@pytest.mark.parametrize(
    "existing_resources",
    [
        None,
        [
            {
                "payload": get_mock_spc_record(resource_group_name="mygroup", name="myspc1"),
                "endpoint": get_spc_endpoint(resource_group_name="mygroup", spc_name="myspc1"),
            }
        ],
        [
            {
                "payload": get_mock_spc_record(resource_group_name="mygroup", name="myspc1"),
                "endpoint": get_spc_endpoint(resource_group_name="mygroup", spc_name="myspc1"),
            },
            {
                "payload": get_mock_spc_record(resource_group_name="mygroup", name="myspc2"),
                "endpoint": get_spc_endpoint(resource_group_name="mygroup", spc_name="myspc2"),
            },
            {
                "payload": get_mock_secretsync_record(resource_group_name="mygroup", name="secretsync1"),
                "endpoint": get_secretsync_endpoint(resource_group_name="mygroup", spc_name="secretsync1"),
            },
            {
                "payload": get_mock_secretsync_record(resource_group_name="mygroup", name="secretsync2"),
                "endpoint": get_secretsync_endpoint(resource_group_name="mygroup", spc_name="secretsync2"),
            },
        ],
    ],
)
def test_secretsync_disable(
    mocked_cmd,
    mocked_responses: responses,
    mocked_ga_runtime_context,
    default_spc_resource_id: Optional[str],
    existing_resources: Optional[list[dict]],
):
    resource_group_name = generate_random_string()

    # Instance fetch mock
    instance_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    instance_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        default_spc_resource_id=default_spc_resource_id,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=instance_record,
        status=200,
        content_type="application/json",
    )

    # Custom location fetch mock
    cl_endpoint = get_custom_location_endpoint(resource_group_name=resource_group_name, custom_location_name=".*")
    cl_payload = get_mock_custom_location_record(name=generate_random_string(), resource_group_name=resource_group_name)
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cl_endpoint),
        json=cl_payload,
        status=200,
        content_type="application/json",
    )

    arg_data = []
    if existing_resources:
        arg_data.extend(r["payload"] for r in existing_resources)
        for r in existing_resources:
            mocked_responses.add(
                method=responses.DELETE,
                url=r["endpoint"],
                status=204,
                content_type="application/json",
            )

    # Resource Graph POST
    mocked_responses.add(
        method=responses.POST,
        url=ARG_ENDPOINT,
        json={"data": arg_data},
        status=200,
        content_type="application/json",
    )

    if default_spc_resource_id:
        # PUT Instance
        instance_put = mocked_responses.add(
            method=responses.PUT,
            url=instance_endpoint,
            json=instance_record,
            status=200,
            content_type="application/json",
        )

    secretsync_disable(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        confirm_yes=True,
        wait_sec=0.1,
    )

    if default_spc_resource_id:
        instance_put_request = json.loads(instance_put.calls[0].request.body)
        assert "defaultSecretProviderClassRef" not in instance_put_request["properties"]


@pytest.mark.parametrize(
    "usage_type",
    [None, IdentityUsageType.DATAFLOW.value, IdentityUsageType.SCHEMA.value, IdentityUsageType.WASM_GRAPH.value],
)
@pytest.mark.parametrize(
    "use_self_hosted_issuer",
    [None, True],
)
@pytest.mark.parametrize(
    "fc_name",
    [None, generate_random_string()],
)
@pytest.mark.parametrize(
    "initial_identities",
    [
        None,
        {
            generate_resource_id(
                resource_group_name="a",
                resource_provider="Microsoft.ManagedIdentity",
                resource_path="/userAssignedIdentities/a",
            ): {}
        },
    ],
)
@pytest.mark.parametrize(
    "skip_sr_ra",
    [None, True],
)
@pytest.mark.parametrize(
    "custom_sr_role_id",
    [None, "/custom/schema/role/id"],
)
def test_add_mi_user_assigned(
    mocked_cmd,
    mocked_responses: responses,
    mocker,
    usage_type: Optional[str],
    use_self_hosted_issuer: Optional[bool],
    fc_name: Optional[str],
    initial_identities: Optional[dict],
    skip_sr_ra: Optional[bool],
    custom_sr_role_id: Optional[str],
):
    mocked_installed_extension = mocker.patch.object(
        Instances,
        "get_installed_extension",
        return_value={"properties": {"currentVersion": "1.5.90", "releaseTrain": "stable"}},
    )
    oidc_issuer_def = {
        "oidcIssuerProfile": {
            "enabled": True,
            "selfHostedIssuerUrl": "https://localhost.selfHostedIssuer",
            "issuerUrl": "https://localhost.systemIssuer",
        },
        "securityProfile": {"workloadIdentity": {"enabled": True}},
    }

    resource_group_name = generate_random_string()

    # Instance fetch mock
    instance_name = generate_random_string()
    instance_endpoint = get_instance_endpoint(resource_group_name=resource_group_name, instance_name=instance_name)
    instance_record = get_mock_instance_record(
        name=instance_name,
        resource_group_name=resource_group_name,
        identity_map=initial_identities,
    )
    mocked_responses.add(
        method=responses.GET,
        url=instance_endpoint,
        json=instance_record,
        status=200,
        content_type="application/json",
    )

    # UAMI fetch mock
    uami_name = generate_random_string()
    uami_endpoint = get_uami_endpoint(resource_group_name=resource_group_name, uami_name=uami_name)
    uami_resource_id = generate_resource_id(
        resource_group_name=resource_group_name,
        resource_provider="Microsoft.ManagedIdentity",
        resource_path=f"/userAssignedIdentities/{uami_name}",
    )
    client_id = generate_uuid()
    principal_id = generate_uuid()
    mocked_responses.add(
        method=responses.GET,
        url=uami_endpoint,
        json={"properties": {"clientId": client_id, "principalId": principal_id}},
        status=200,
        content_type="application/json",
    )

    # Custom location fetch mock
    cl_endpoint = get_custom_location_endpoint(resource_group_name=resource_group_name, custom_location_name=".*")
    cl_payload = get_mock_custom_location_record(name=generate_random_string(), resource_group_name=resource_group_name)
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cl_endpoint),
        json=cl_payload,
        status=200,
        content_type="application/json",
    )

    # Cluster fetch mock
    cluster_location = generate_random_string()
    cluster_name = generate_random_string()
    cluster_endpoint = get_cluster_url(cluster_rg=".*", cluster_name=".*")
    mocked_responses.add(
        method=responses.GET,
        url=re.compile(cluster_endpoint),
        json={
            "id": generate_resource_id(
                resource_group_name=resource_group_name,
                resource_provider="Microsoft.Kubernetes",
                resource_path=f"/connectedClusters/{cluster_name}",
            ),
            "name": cluster_name,
            "properties": {**oidc_issuer_def},
            "location": cluster_location,
        },
        status=200,
        content_type="application/json",
    )

    # Federation fetch
    # TODO: assert when already federated.
    mocked_responses.add(
        method=responses.GET,
        url=get_federated_creds_url(uami_rg_name=resource_group_name, uami_name=uami_name),
        json={"value": []},
        status=200,
        content_type="application/json",
    )
    # Federation PUT
    if use_self_hosted_issuer:
        oidc_issuer = oidc_issuer_def["oidcIssuerProfile"].get("selfHostedIssuerUrl")
    else:
        oidc_issuer = oidc_issuer_def["oidcIssuerProfile"].get("issuerUrl")

    use_service_account = SERVICE_ACCOUNT_DATAFLOW
    if usage_type == IdentityUsageType.SCHEMA.value:
        use_service_account = SERVICE_ACCOUNT_SCHEMA
    if usage_type == IdentityUsageType.WASM_GRAPH.value:
        use_service_account = SERVICE_ACCOUNT_WASM

    subject = f"system:serviceaccount:{cl_payload['properties']['namespace']}:{use_service_account}"
    federation_capture = mocked_responses.add(
        method=responses.PUT,
        url=get_federated_creds_url(
            uami_rg_name=resource_group_name,
            uami_name=uami_name,
            fc_name=fc_name or get_fc_name(cluster_name=cluster_name, oidc_issuer=oidc_issuer, subject=subject),
        ),
        json={},
        status=200,
        content_type="application/json",
    )

    schema_ra_capture = None
    instance_update_call_index = -1  # If no role assignment, instance update is last API call.
    if usage_type == IdentityUsageType.SCHEMA.value and not skip_sr_ra:
        instance_update_call_index = -3  # Role assignment adds 2 calls.
        schema_registry_resource_id = instance_record["properties"]["schemaRegistryRef"]["resourceId"]
        schema_ra_get_endpoint = append_role_assignment_endpoint(
            resource_endpoint=f"{BASE_URL}{schema_registry_resource_id}",
            filter_query=f"principalId eq '{principal_id}'",
        )
        mocked_responses.add(
            method=responses.GET,
            url=schema_ra_get_endpoint,
            json={"value": []},
            status=200,
            content_type="application/json",
        )

        # Schema registry role assignment PUT mock
        schema_ra_put_endpoint = append_role_assignment_endpoint(
            resource_endpoint=f"{BASE_URL}{schema_registry_resource_id}", ra_name=".*"
        )
        schema_ra_capture = mocked_responses.add(
            method=responses.PUT,
            url=re.compile(schema_ra_put_endpoint),
            json={},
            status=200,
            content_type="application/json",
        )

    # Instance PUT
    mocked_responses.add_callback(method=responses.PUT, url=instance_endpoint, callback=echo_callback)
    result = instance_identity_assign(
        cmd=mocked_cmd,
        instance_name=instance_name,
        resource_group_name=resource_group_name,
        mi_user_assigned=uami_resource_id,
        federated_credential_name=fc_name,
        usage_type=usage_type,
        use_self_hosted_issuer=use_self_hosted_issuer,
        skip_sr_ra=skip_sr_ra,
        custom_sr_role_id=custom_sr_role_id,
        wait_sec=0.1,
    )

    instance_put_request = list(mocked_responses.calls)[instance_update_call_index].request
    instance_payload: dict = json.loads(instance_put_request.body)
    identity_payload = instance_payload.get("identity")

    assert identity_payload
    assert identity_payload["type"] == "UserAssigned"
    to_assert_uamis = [uami_resource_id]
    if initial_identities:
        to_assert_uamis.extend(list(initial_identities.keys()))

    for uami in to_assert_uamis:
        assert uami in identity_payload["userAssignedIdentities"]
        assert identity_payload["userAssignedIdentities"][uami] == {}

    assert result == instance_payload
    federation_payload: dict = json.loads(federation_capture.calls[0].request.body)
    assert federation_payload["properties"]["subject"] == subject
    assert federation_payload["properties"]["issuer"] == oidc_issuer
    assert federation_payload["properties"]["audiences"] == ["api://AzureADTokenExchange"]
    assert mocked_installed_extension.called == (usage_type == IdentityUsageType.SCHEMA.value)

    # Assert schema registry role assignment behavior
    if usage_type == IdentityUsageType.SCHEMA.value:
        if skip_sr_ra:
            # Should not have called role assignment
            assert not schema_ra_capture or not schema_ra_capture.calls
            return

        # Should have called role assignment
        assert schema_ra_capture.calls
        schema_ra_payload = json.loads(schema_ra_capture.calls[0].request.body)
        assert schema_ra_payload["properties"]["principalId"] == principal_id
        assert schema_ra_payload["properties"]["principalType"] == "ServicePrincipal"

        # Check the correct role ID was used
        if custom_sr_role_id:
            assert schema_ra_payload["properties"]["roleDefinitionId"] == custom_sr_role_id
        else:
            # Should use default Azure Device Registry Administrator role
            expected_role_id = (
                f"/subscriptions/{ZEROED_SUBSCRIPTION}/providers/Microsoft.Authorization/roleDefinitions"
                f"/{AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID}"
            )
            assert schema_ra_payload["properties"]["roleDefinitionId"] == expected_role_id


RUNTIME_INSTANCE_ID = (
    "/subscriptions/instance-sub/resourceGroups/instance-rg/providers/Microsoft.IoTOperations/instances/aio"
)
RUNTIME_CL_ID = (
    "/subscriptions/cluster-sub/resourceGroups/cluster-rg/providers/Microsoft.ExtendedLocation/customLocations/cl"
)
RUNTIME_CLUSTER_ID = (
    "/subscriptions/cluster-sub/resourceGroups/cluster-rg/providers/Microsoft.Kubernetes/connectedClusters/arc"
)
RUNTIME_EXTENSION_ID = RUNTIME_CLUSTER_ID + "/providers/Microsoft.KubernetesConfiguration/extensions/aio"
RUNTIME_UAMI_ID = (
    "/subscriptions/uami-sub/resourceGroups/uami-rg/providers/Microsoft.ManagedIdentity/userAssignedIdentities/uami"
)
RUNTIME_UAMI_ID_SPECIAL_RG = RUNTIME_UAMI_ID.replace("/uami-rg/", "/uami(rg)/")
RUNTIME_SR_ID = (
    "/subscriptions/sr-sub/resourceGroups/sr-rg/providers/Microsoft.DeviceRegistry/schemaRegistries/sr"
)
RUNTIME_PRINCIPAL_ID = "00000000-0000-0000-0000-000000000001"
INSTANCES_PATH = "azext_edge.edge.providers.orchestration.resources.instances."


def _runtime_extension(version: str, train: str) -> dict:
    return {
        "id": RUNTIME_EXTENSION_ID,
        "properties": {
            "extensionType": "microsoft.iotoperations",
            "currentVersion": version,
            "releaseTrain": train,
            "provisioningState": "Succeeded",
        },
    }


def _setup_schema_identity_assign(mocked_cmd, mocker, extensions) -> tuple:
    instances = Instances(mocked_cmd)
    instance = {
        "id": RUNTIME_INSTANCE_ID,
        "extendedLocation": {"name": RUNTIME_CL_ID, "type": "CustomLocation"},
        "properties": {"provisioningState": "Succeeded", "schemaRegistryRef": {"resourceId": RUNTIME_SR_ID}},
    }
    custom_location = {
        "id": RUNTIME_CL_ID,
        "properties": {
            "namespace": "azure-iot-operations",
            "hostResourceId": RUNTIME_CLUSTER_ID,
            "clusterExtensionIds": [RUNTIME_EXTENSION_ID],
            "provisioningState": "Succeeded",
        },
    }
    mocker.patch.object(instances, "_get_instance_for_write", return_value=instance)
    mocker.patch.object(
        instances.resource_client.resources,
        "get_by_id",
        side_effect=lambda resource_id, **_: (
            custom_location if resource_id == RUNTIME_CL_ID else {"properties": {"principalId": RUNTIME_PRINCIPAL_ID}}
        ),
    )
    mocker.patch.object(instances, "get_resource_map").return_value.connected_cluster.resource = {"name": "arc"}
    mocker.patch.object(instances, "_ensure_oidc_issuer", return_value="https://issuer.example/")
    clusters = mocker.patch(INSTANCES_PATH + "get_connectedk8s_mgmt_client")
    clusters.return_value.connected_cluster.get.return_value = {
        "id": RUNTIME_CLUSTER_ID, "properties": {"connectivityStatus": "Connected"},
    }
    list_extensions = mocker.patch(INSTANCES_PATH + "get_clusterconfig_mgmt_client").return_value.extensions.list
    if isinstance(extensions, Exception):
        list_extensions.side_effect = extensions
    else:
        list_extensions.return_value = extensions
    writes = Mock()
    writes.attach_mock(mocker.patch.object(instances, "federate_msi"), "federate")
    writes.attach_mock(mocker.patch.object(instances, "_update", return_value=instance), "update")
    writes.attach_mock(mocker.patch.object(instances.permission_manager, "apply_role_assignment"), "role")
    find_cred = mocker.patch.object(instances, "_find_federated_cred", return_value=None)
    return instances, writes, find_cred


@pytest.mark.parametrize(
    "cloud_name, version, train, expected_service_account",
    [
        ("AzureCloud", "1.5.82", "integration", SERVICE_ACCOUNT_SCHEMA),
        ("AzureCloud", "1.5.90", "stable", SERVICE_ACCOUNT_SCHEMA),
        ("AzureUSGovernment", "1.5.46", "stable", SERVICE_ACCOUNT_SCHEMA),
        ("AzureCloud", "1.6.0-preview.57", "preview", SERVICE_ACCOUNT_EDGE_REGISTRY),
        ("AzureCloud", "1.6.0-preview.103", "integration", SERVICE_ACCOUNT_EDGE_REGISTRY),
        ("AzureCloud", "1.6.0-preview.103", "dev", SERVICE_ACCOUNT_EDGE_REGISTRY),
        ("AzureCloud", "1.6.0-rc.1", "integration", SERVICE_ACCOUNT_EDGE_REGISTRY),
        ("AzureCloud", "1.6.0", "stable", SERVICE_ACCOUNT_EDGE_REGISTRY),
        ("AzureCloud", "1.7.2", "stable", SERVICE_ACCOUNT_EDGE_REGISTRY),
    ],
)
def test_add_mi_user_assigned_schema_federates_runtime_service_account(
    mocked_cmd, mocker, cloud_name: str, version: str, train: str, expected_service_account: str
):
    mocked_cmd.cli_ctx.cloud.name = cloud_name
    instances, writes, find_cred = _setup_schema_identity_assign(
        mocked_cmd, mocker, [_runtime_extension(version, train)]
    )
    mocked_logger = mocker.patch(INSTANCES_PATH + "logger")

    instances.add_mi_user_assigned(
        "aio", "instance-rg", RUNTIME_UAMI_ID, IdentityUsageType.SCHEMA.value, skip_sr_ra=True
    )

    subject = f"system:serviceaccount:azure-iot-operations:{expected_service_account}"
    writes.federate.assert_called_once()
    assert writes.federate.call_args.kwargs["subject"] == subject
    assert writes.federate.call_args.kwargs["federated_credential_name"] == get_fc_name(
        cluster_name="arc", oidc_issuer="https://issuer.example/", subject=subject
    )
    writes.update.assert_called_once()
    writes.role.assert_not_called()
    warning = mocked_logger.warning.call_args_list[0]
    assert warning.args[1] == expected_service_account
    assert "Role assignment was skipped" in warning.args[2]
    assert warning.args[3:] == (expected_service_account, "azure-iot-operations")
    is_edge = expected_service_account == SERVICE_ACCOUNT_EDGE_REGISTRY
    assert find_cred.called == is_edge
    if is_edge:
        assert find_cred.call_args.kwargs["subject"] == (
            f"system:serviceaccount:azure-iot-operations:{SERVICE_ACCOUNT_SCHEMA}"
        )


@pytest.mark.parametrize("custom_sr_role_id", [None, "/subscriptions/sr-sub/providers/roleDefinitions/custom"])
def test_add_mi_user_assigned_schema_role_assignment_on_edge_registry(mocked_cmd, mocker, custom_sr_role_id):
    instances, writes, _ = _setup_schema_identity_assign(
        mocked_cmd, mocker, [_runtime_extension("1.6.0-preview.103", "integration")]
    )
    mocked_logger = mocker.patch(INSTANCES_PATH + "logger")

    instances.add_mi_user_assigned(
        "aio", "instance-rg", RUNTIME_UAMI_ID, IdentityUsageType.SCHEMA.value, custom_sr_role_id=custom_sr_role_id
    )

    assert [c[0] for c in writes.mock_calls] == ["federate", "update", "role"]
    assert writes.federate.call_args.kwargs["subject"] == (
        f"system:serviceaccount:azure-iot-operations:{SERVICE_ACCOUNT_EDGE_REGISTRY}"
    )
    role_kwargs = writes.role.call_args.kwargs
    assert role_kwargs["scope"] == RUNTIME_SR_ID
    assert role_kwargs["principal_id"] == RUNTIME_PRINCIPAL_ID
    assert role_kwargs["role_def_id"] == (
        custom_sr_role_id
        or "/subscriptions/sr-sub/providers/Microsoft.Authorization/roleDefinitions/"
        f"{AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID}"
    )
    assert mocked_logger.warning.call_args.args[2] == ""


@pytest.mark.parametrize(
    "stale_cred, lookup_error, expected_warnings",
    [
        (None, None, 1),
        ({"name": "abc1234"}, None, 2),
        (None, ServiceRequestError("DNS failure"), 1),
    ],
)
def test_add_mi_user_assigned_schema_warns_unused_credential(
    mocked_cmd, mocker, stale_cred, lookup_error, expected_warnings
):
    instances, _, find_cred = _setup_schema_identity_assign(
        mocked_cmd, mocker, [_runtime_extension("1.6.0-preview.103", "integration")]
    )
    find_cred.return_value = stale_cred
    find_cred.side_effect = lookup_error
    mocked_logger = mocker.patch(INSTANCES_PATH + "logger")

    instances.add_mi_user_assigned(
        "aio", "instance-rg", RUNTIME_UAMI_ID_SPECIAL_RG, IdentityUsageType.SCHEMA.value, skip_sr_ra=True
    )

    assert find_cred.call_args.kwargs["match_trailing_slash"] is True
    assert mocked_logger.warning.call_count == expected_warnings
    if stale_cred:
        message = mocked_logger.warning.call_args.args[0] % mocked_logger.warning.call_args.args[1:]
        assert "credential 'abc1234' for service account 'adr-schema-registry'" in message
        # Double quotes, not POSIX single quotes, so the command also works in PowerShell and cmd.
        assert message.endswith(
            'run: az identity federated-credential delete --subscription uami-sub -g "uami(rg)" '
            "--identity-name uami -n abc1234 --yes"
        )


@pytest.mark.parametrize(
    "extensions, reason",
    [
        ([], "Expected exactly one AIO extension"),
        (
            [{"id": RUNTIME_EXTENSION_ID, "properties": {"extensionType": "microsoft.iotoperations"}}],
            "currentVersion is missing",
        ),
        ([_runtime_extension("not-a-version", "stable")], "Unable to validate AIO runtime version"),
        (HttpResponseError(message="(AuthorizationFailed) Forbidden"), "AuthorizationFailed"),
        (ServiceRequestError("Name or service not known"), "Name or service not known"),
    ],
)
@pytest.mark.parametrize("skip_sr_ra", [False, True])
def test_add_mi_user_assigned_schema_runtime_failure_precedes_writes(
    mocked_cmd, mocker, extensions, reason, skip_sr_ra
):
    instances, writes, _ = _setup_schema_identity_assign(mocked_cmd, mocker, extensions)
    instances.iotops_api_version = "2026-07-01"

    with pytest.raises(ValidationError) as ex:
        instances.add_mi_user_assigned(
            "aio", "instance-rg", RUNTIME_UAMI_ID_SPECIAL_RG, IdentityUsageType.SCHEMA.value, skip_sr_ra=skip_sr_ra
        )

    error = str(ex.value)
    subject = f"system:serviceaccount:azure-iot-operations:{SERVICE_ACCOUNT_EDGE_REGISTRY}"
    fc_name = get_fc_name(cluster_name="arc", oidc_issuer="https://issuer.example/", subject=subject)
    assert "Unable to determine the AIO version of instance 'aio'" in error
    assert reason in error
    identity = json.dumps(
        {"identity": {"type": "UserAssigned", "userAssignedIdentities": {RUNTIME_UAMI_ID_SPECIAL_RG: {}}}},
        separators=(",", ":"),
    )
    # Inline JSON and POSIX single quotes do not paste into PowerShell and cmd; the JSON goes in a file instead.
    expected_steps = [
        "az identity federated-credential create --subscription uami-sub -g \"uami(rg)\" --identity-name uami "
        f"-n {fc_name} --issuer https://issuer.example/ --subject {subject} --audiences api://AzureADTokenExchange",
        "Save this JSON as 'identity.json' in the current folder, then run the next command:",
        identity,
        f'az rest --method patch --url "{RUNTIME_INSTANCE_ID}?api-version=2026-07-01" --body "@identity.json"',
    ]
    if not skip_sr_ra:
        expected_steps.append(
            "az role assignment create --assignee-object-id "
            f"{RUNTIME_PRINCIPAL_ID} --assignee-principal-type ServicePrincipal "
            f"--role {AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID} --scope {RUNTIME_SR_ID}"
        )
    assert error.split("in the subject.\n  ", 1)[1].split("\n  ") == expected_steps
    assert not writes.mock_calls
