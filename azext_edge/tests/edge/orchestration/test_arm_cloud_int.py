# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""Read-only ARM authentication checks, run separately with each cloud's Azure CLI login."""

import os
from copy import copy, deepcopy
from types import SimpleNamespace

import pytest
from azure.cli.core import get_default_cli
from azure.cli.core.commands.client_factory import get_subscription_id

from azext_edge.edge.providers.orchestration.permissions import PermissionManager
from azext_edge.edge.providers.orchestration.resources.instances import Instances
from azext_edge.edge.providers.orchestration.resources.schema_registries import SchemaRegistries
from azext_edge.edge.providers.orchestration.runtime_catalog import get_runtime_catalog
from azext_edge.edge.providers.orchestration.runtime_profiles import RuntimeChannel
from azext_edge.edge.util.az_client import get_resource_client, get_iotops_mgmt_client
from azext_edge.edge.util.az_client import parse_resource_id
from azext_edge.edge.util.cloud_config import CloudConfig, CLOUD_AZURE_PUBLIC


pytestmark = [pytest.mark.rpsaas, pytest.mark.integration, pytest.mark.requires_network]


@pytest.fixture(params=["AzureCloud", "AzureUSGovernment"])
def cloud_cmd(request):
    cli_ctx = get_default_cli()
    if cli_ctx.cloud.name != request.param:
        pytest.skip(f"Requires an Azure CLI login to {request.param}; active cloud is {cli_ctx.cloud.name}.")
    subscription = get_subscription_id(cli_ctx)
    isolated_ctx = copy(cli_ctx)
    isolated_ctx.cloud = deepcopy(cli_ctx.cloud)
    isolated_ctx.data = {**cli_ctx.data, "subscription_id": subscription}
    return SimpleNamespace(cli_ctx=isolated_ctx)


@pytest.fixture(params=["active-endpoint", "custom-endpoint"])
def arm_target(request, cloud_cmd):
    if request.param == "custom-endpoint":
        endpoint = os.environ.get("azext_edge_arm_endpoint")
        if not endpoint:
            pytest.skip("Set azext_edge_arm_endpoint to test a custom ARM routing endpoint.")
        cloud_cmd.cli_ctx.cloud.endpoints.resource_manager = endpoint
    return cloud_cmd


def test_arm_factory_authentication(arm_target):
    """Exercise endpoint-only factory defaults with a real token and ARM response."""
    cloud = CloudConfig(arm_target)
    with get_resource_client(
        subscription_id=get_subscription_id(arm_target.cli_ctx), endpoint=cloud.arm_endpoint,
    ) as client:
        page = next(client.resource_groups.list().by_page())
        subscription = get_subscription_id(arm_target.cli_ctx)
        for group in page:
            assert group["id"].lower().startswith(f"/subscriptions/{subscription}/resourcegroups/".lower())


def test_schema_registry_authentication(arm_target):
    """Exercise the same provider path as schema registry show/list without creating resources."""
    registry_id = os.environ.get("azext_edge_schema_registry_id")
    if registry_id:
        arm_target.cli_ctx.data["subscription_id"] = parse_resource_id(registry_id).subscription_id
    provider = SchemaRegistries(arm_target)
    with provider.registry_mgmt_client:
        if registry_id:
            parsed = parse_resource_id(registry_id)
        else:
            registry = next(iter(provider.list()), None)
            assert registry is not None, (
                "No schema registry found. Set azext_edge_schema_registry_id to an existing registry."
            )
            registry_id = registry["id"]
            parsed = parse_resource_id(registry_id)
        result = provider.show(parsed.resource_name, parsed.resource_group_name)
        assert result["id"].lower() == registry_id.lower()
        assert result["properties"]["namespace"]


def test_preview_arm_authentication(arm_target):
    """Read the preview instance API with real ARM authentication; do not deploy or upgrade."""
    cloud = CloudConfig(arm_target)
    if cloud.name != CLOUD_AZURE_PUBLIC:
        pytest.skip("The AIO preview runtime is supported only in AzureCloud.")
    profile = get_runtime_catalog(cloud.name).get(RuntimeChannel.PREVIEW)
    with get_iotops_mgmt_client(
        subscription_id=get_subscription_id(arm_target.cli_ctx),
        api_version=profile.iotops_api_version,
        **cloud.arm_client_kwargs,
    ) as client:
        page = next(client.instance.list_by_subscription().by_page())
        for instance in page:
            assert instance["type"].lower() == "microsoft.iotoperations/instances"


@pytest.mark.parametrize("channel", ["stable", "preview"])
def test_existing_cluster_authentication(arm_target, channel):
    """Verify instance, runtime discovery, resource-group, schema-registry, and RBAC reads."""
    if os.environ.get("azext_edge_runtime_channel") != channel:
        pytest.skip(f"Set azext_edge_runtime_channel={channel} to qualify a {channel} cluster.")
    name = os.environ.get("azext_edge_instance")
    group = os.environ.get("azext_edge_rg")
    assert name and group, "Cluster qualification requires azext_edge_instance and azext_edge_rg."
    cloud = CloudConfig(arm_target)
    catalog = get_runtime_catalog(cloud.name)
    profile = catalog.get(RuntimeChannel(channel))
    provider = Instances(arm_target)
    instance = provider.show(name, group)
    instance = provider.use_runtime_profile(profile, instance)
    assert instance["name"] == name
    runtime = provider.get_runtime_context(instance, catalog.qualification_identities)
    runtime.require_ready()
    assert runtime.identity.channel == RuntimeChannel(channel)
    assert provider.get_resource_group(group)["name"].lower() == group.lower()

    registry_id = instance["properties"]["schemaRegistryRef"]["resourceId"]
    parsed = parse_resource_id(registry_id)
    arm_target.cli_ctx.data["subscription_id"] = parsed.subscription_id
    registry_provider = SchemaRegistries(arm_target)
    with registry_provider.registry_mgmt_client:
        registry = registry_provider.show(parsed.resource_name, parsed.resource_group_name)
        assert registry["id"].lower() == registry_id.lower()

    permissions = PermissionManager(**provider._get_client_kwargs())
    with permissions.authz_client:
        granted = list(permissions.authz_client.permissions.list_for_resource_group(group))
        assert granted, "The signed-in principal has no resource-group permissions."
