# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

import hashlib
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import responses
from azure.cli.core.azclierror import ValidationError
from azure.cli.core.cloud import CloudSuffixes

from azext_edge.edge.util.oci_client import OciRegistryClient
from azext_edge.tests.helpers import build_mock_cmd_for_cloud


MODULE = "azext_edge.edge.util.oci_client"
REFERENCE = "example.azurecr.io/connectors/custom-metadata:1.0"
MANIFEST = {"config": {"mediaType": "application/json"}, "layers": []}
INVALID_REGISTRIES = [
    "attacker.example#.azurecr.io", "attacker.example?.azurecr.io",
    "attacker.example\\.azurecr.io", "attacker.example%23.azurecr.io",
    "user@example.azurecr.io", "example.azurecr.io@attacker.example",
    " example.azurecr.io", "example.azurecr.io\n", "example.\tazurecr.io",
    "example.\x00azurecr.io", "ex\u00e4mple.azurecr.io", "example..azurecr.io",
    "-example.azurecr.io", "example-.azurecr.io", "example.azurecr.io.",
    "example.azurecr.io:0", "example.azurecr.io:65536", "example.azurecr.io:443:80",
    "example.azurecr.io:",
]


@pytest.fixture
def acr_context(mocker):
    cmd = build_mock_cmd_for_cloud("AzureCloud")
    cmd.cli_ctx.data = {"tenant_id": "test-tenant"}
    credential = mocker.patch(
        f"{MODULE}.AZURE_CLI_CREDENTIAL.get_token", return_value=SimpleNamespace(token="fake-entra-token"),
    )
    return cmd, credential


@pytest.mark.parametrize("registry", INVALID_REGISTRIES)
@pytest.mark.parametrize("entry", ["manifest", "blob", "first_layer", "tags", "auth", "exchange", "anonymous"])
def test_invalid_registry_rejected_before_credentials_or_network(mocker, acr_context, registry, entry):
    cmd, credential = acr_context
    with OciRegistryClient() as client:
        send = mocker.patch.object(client, "send_request", side_effect=AssertionError("Unexpected network request"))
        with pytest.raises(ValidationError):
            if entry == "manifest":
                client.fetch_manifest(f"{registry}/repo:1.0", cmd=cmd)
            elif entry == "blob":
                client.fetch_blob(f"{registry}/repo:1.0", digest="sha256:abc", cmd=cmd)
            elif entry == "first_layer":
                client.fetch_first_layer(f"{registry}/repo:1.0", cmd=cmd)
            elif entry == "tags":
                client.list_tags(f"{registry}/repo", cmd=cmd)
            elif entry == "auth":
                client._get_auth_headers(registry, "repo", cmd=cmd)
            elif entry == "exchange":
                client._get_acr_access_token(cmd, registry, "repo")
            else:
                client._get_anonymous_token(registry, "repo")
        credential.assert_not_called()
        send.assert_not_called()


@pytest.mark.parametrize("cloud,suffix", [
    ("AzureCloud", ".azurecr.io"),
    ("AzureUSGovernment", ".azurecr.us"),
    ("AzureChinaCloud", ".azurecr.cn"),
])
def test_acr_exchange_uses_canonical_host_and_acr_audience(mocker, cloud, suffix):
    cmd = build_mock_cmd_for_cloud(cloud)
    cmd.cli_ctx.data = {"tenant_id": "test-tenant"}
    credential = mocker.patch(
        f"{MODULE}.AZURE_CLI_CREDENTIAL.get_token", return_value=SimpleNamespace(token="fake-entra-token"),
    )
    host = f"example{suffix}"
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        transport.post(f"https://{host}/oauth2/exchange", json={"refresh_token": "fake-refresh-token"})
        transport.post(f"https://{host}/oauth2/token", json={"access_token": "fake-acr-token"})
        transport.get(f"https://{host}/v2/repo/manifests/1.0", json=MANIFEST)
        assert client.fetch_manifest(f"{host.upper()}/repo:1.0", cmd=cmd) == MANIFEST
        credential.assert_called_once_with("https://containerregistry.azure.net/.default")
        exchange = parse_qs(transport.calls[0].request.body)
        assert exchange == {
            "grant_type": ["access_token"], "service": [host],
            "tenant": ["test-tenant"], "access_token": ["fake-entra-token"],
        }
        assert parse_qs(transport.calls[1].request.body) == {
            "grant_type": ["refresh_token"], "service": [host],
            "scope": ["repository:repo:pull"], "refresh_token": ["fake-refresh-token"],
        }
        assert transport.calls[2].request.headers["Authorization"] == "Bearer fake-acr-token"


def test_acr_credential_failure_never_falls_back_to_arm(acr_context, caplog):
    cmd, credential = acr_context
    credential.side_effect = RuntimeError("Fresh consent required")
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        transport.get("https://example.azurecr.io/v2/", status=200)
        transport.get("https://example.azurecr.io/v2/connectors/custom-metadata/manifests/1.0", json=MANIFEST)
        assert client.fetch_manifest(REFERENCE, cmd=cmd) == MANIFEST
        credential.assert_called_once_with("https://containerregistry.azure.net/.default")
        assert "Failed to obtain Microsoft Entra token for ACR" in caplog.text
        assert all(call.request.method == "GET" for call in transport.calls)
        assert all("Authorization" not in call.request.headers for call in transport.calls)


@pytest.mark.parametrize("registry", [
    "attacker.example", "azurecr.io", "example.azurecr.io.attacker.example",
    "exampleazurecr.io", "example.azurecr.us", "example.azurecr.io:443",
    "example.azurecr.io/path",
])
def test_direct_exchange_rejects_non_acr_and_acr_ports(mocker, acr_context, registry):
    cmd, credential = acr_context
    with OciRegistryClient() as client:
        send = mocker.patch.object(client, "send_request")
        with pytest.raises(ValidationError):
            client._get_acr_access_token(cmd, registry, "repo")
        credential.assert_not_called()
        send.assert_not_called()


@pytest.mark.parametrize("suffix", [None, "", "..azurecr.io", ".azurecr.io:443", ".azurecr.io#"])
def test_invalid_cloud_suffix_does_not_fall_back(mocker, acr_context, suffix):
    cmd, credential = acr_context
    mocker.patch(f"{MODULE}.CloudConfig", return_value=SimpleNamespace(acr_suffix=suffix))
    with OciRegistryClient() as client:
        send = mocker.patch.object(client, "send_request")
        with pytest.raises(ValidationError):
            client.fetch_manifest(REFERENCE, cmd=cmd)
        credential.assert_not_called()
        send.assert_not_called()


@pytest.mark.parametrize("registry", ["mcr.microsoft.com", "example.azurecr.io"])
@pytest.mark.parametrize("suffixes", [CloudSuffixes(), SimpleNamespace()])
def test_missing_cloud_suffix_allows_anonymous_pulls(acr_context, registry, suffixes):
    cmd, credential = acr_context
    cmd.cli_ctx.cloud.suffixes = suffixes
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        transport.get(
            f"https://{registry}/v2/", status=401,
            headers={"WWW-Authenticate": f'Bearer realm="https://{registry}/token",service="{registry}"'},
        )
        transport.get(f"https://{registry}/token", json={"token": "public-token"})
        transport.get(f"https://{registry}/v2/repo/manifests/latest", json=MANIFEST)
        assert client.fetch_manifest(f"{registry}/repo", cmd=cmd) == MANIFEST
        credential.assert_not_called()
        assert len(transport.calls) == 3
        assert all(call.request.method == "GET" for call in transport.calls)
        assert transport.calls[-1].request.headers["Authorization"] == "Bearer public-token"


def test_missing_cloud_suffix_rejects_direct_acr_exchange(mocker, acr_context):
    cmd, credential = acr_context
    cmd.cli_ctx.cloud.suffixes = CloudSuffixes()
    with OciRegistryClient() as client:
        send = mocker.patch.object(client, "send_request")
        with pytest.raises(ValidationError, match="ACR credentials require"):
            client._get_acr_access_token(cmd, "example.azurecr.io", "repo")
        credential.assert_not_called()
        send.assert_not_called()


@pytest.mark.parametrize("stage", ["exchange", "token"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_token_posts_never_follow_redirects(acr_context, stage, status):
    cmd, _ = acr_context
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        if stage == "token":
            transport.post("https://example.azurecr.io/oauth2/exchange", json={"refresh_token": "fake-refresh"})
        transport.post(
            f"https://example.azurecr.io/oauth2/{stage}", status=status,
            headers={"Location": "https://attacker.example/collect"},
        )
        assert client._get_acr_access_token(cmd, "example.azurecr.io", "repo") is None
        assert len(transport.calls) == (2 if stage == "token" else 1)


def test_manifest_does_not_forward_bearer_on_redirect(mocker):
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        mocker.patch.object(client, "_get_auth_headers", return_value={"Authorization": "Bearer fake-acr-token"})
        transport.get(
            "https://example.azurecr.io/v2/connectors/custom-metadata/manifests/1.0", status=307,
            headers={"Location": "https://attacker.example/manifest"},
        )
        with pytest.raises(ValidationError, match="307"):
            client.fetch_manifest(REFERENCE)
        assert len(transport.calls) == 1


@pytest.mark.parametrize("registry", [
    "public.example:5000", "example.azurecr.us", "exampleazurecr.io", "example.azurecr.io:443",
])
def test_non_acr_registry_remains_anonymous(acr_context, registry):
    cmd, credential = acr_context
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        transport.get(f"https://{registry}/v2/", status=200)
        transport.get(f"https://{registry}/v2/repo/manifests/latest", json=MANIFEST)
        assert client.fetch_manifest(f"{registry}/repo", cmd=cmd) == MANIFEST
        credential.assert_not_called()
        assert all("Authorization" not in call.request.headers for call in transport.calls)


@pytest.mark.parametrize("destination,authorized", [
    ("/download/blob?sig=test", True),
    ("https://cdn.example/blob?sig=test", False),
    ("https://example.azurecr.io:8443/blob", False),
])
def test_blob_redirects_strip_bearer_across_origins(mocker, destination, authorized):
    content = b"connector metadata"
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        headers = {"Authorization": "Bearer fake-acr-token"}
        mocker.patch.object(client, "_get_auth_headers", return_value=headers)
        transport.get(
            f"https://example.azurecr.io/v2/connectors/custom-metadata/blobs/{digest}", status=307,
            headers={"Location": destination},
        )
        target = f"https://example.azurecr.io{destination}" if destination.startswith("/") else destination
        transport.get(target, body=content)
        assert client.fetch_blob(REFERENCE, digest).content == content
        assert ("Authorization" in transport.calls[1].request.headers) is authorized
        assert headers == {"Authorization": "Bearer fake-acr-token"}


@pytest.mark.parametrize("destination", [
    "http://example.azurecr.io/blob", "https://user@attacker.example/blob",
    "https://attacker.example\\@example.azurecr.io/blob", "https://example.azurecr.io:invalid/blob",
    "https://attacker.example/blob#fragment", " https://attacker.example/blob",
])
def test_blob_rejects_unsafe_redirects(mocker, destination):
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        mocker.patch.object(client, "_get_auth_headers", return_value={"Authorization": "Bearer fake-acr-token"})
        transport.get(
            "https://example.azurecr.io/v2/connectors/custom-metadata/blobs/sha256:abc", status=307,
            headers={"Location": destination},
        )
        with pytest.raises(ValidationError):
            client.fetch_blob(REFERENCE, "sha256:abc")
        assert len(transport.calls) == 1


def test_blob_redirect_cycle_is_bounded_and_does_not_restore_credentials(mocker):
    url = "https://example.azurecr.io/v2/connectors/custom-metadata/blobs/sha256:abc"
    with responses.RequestsMock() as transport, OciRegistryClient() as client:
        mocker.patch.object(client, "_get_auth_headers", return_value={"Authorization": "Bearer fake-acr-token"})
        transport.get(url, status=307, headers={"Location": "https://cdn.example/blob"})
        transport.get("https://cdn.example/blob", status=307, headers={"Location": url})
        with pytest.raises(ValidationError, match="redirect limit"):
            client.fetch_blob(REFERENCE, "sha256:abc")
        assert len(transport.calls) == 10
        assert all("Authorization" not in call.request.headers for call in transport.calls[1:])


@pytest.mark.parametrize("delimiter", ["#", "?", "\\"])
@pytest.mark.parametrize("field", ["connectorMetadataRef", "configurationSchemaRefs"])
def test_endpoint_schema_rejects_malicious_arm_references(mocker, acr_context, delimiter, field, caplog):
    from azext_edge.edge.providers.orchestration.resources.connector_templates import ConnectorTemplates

    cmd, credential = acr_context
    reference = f"attacker.example{delimiter}.azurecr.io/connectors/custom-metadata:1.0"
    endpoint = {"endpointType": "Contoso.Custom"}
    properties = {"deviceInboundEndpointTypes": [endpoint], "provisioningState": "Failed"}
    if field == "connectorMetadataRef":
        properties[field] = reference
    else:
        endpoint[field] = {"additionalConfigSchemaRef": reference}
    templates = mocker.Mock(spec=ConnectorTemplates, cmd=cmd)
    templates.get_connector_template_for_type.return_value = {"properties": properties}
    with OciRegistryClient() as client:
        mocker.patch(
            "azext_edge.edge.providers.orchestration.resources.connector_templates.get_oci_client",
            return_value=client,
        )
        send = mocker.patch.object(client, "send_request", side_effect=AssertionError("Unexpected network request"))
        assert ConnectorTemplates.get_endpoint_schema(templates, "instance", "rg", "Contoso.Custom") == {
            "connectorType": "Contoso.Custom", "endpointConfig": {},
        }
        assert "Failed to fetch" in caplog.text
        credential.assert_not_called()
        send.assert_not_called()


@pytest.mark.parametrize("delimiter", ["#", "?", "\\"])
def test_asset_metadata_rejects_malicious_arm_reference(mocker, acr_context, delimiter):
    from azext_edge.edge.providers.adr.namespace_assets import NamespaceAssets

    cmd, credential = acr_context
    templates = mocker.patch(
        "azext_edge.edge.providers.orchestration.resources.connector_templates.ConnectorTemplates",
    ).return_value
    templates.get_connector_template_for_type.return_value = {"properties": {
        "connectorMetadataRef": f"attacker.example{delimiter}.azurecr.io/connectors/custom-metadata:1.0",
    }}
    assets = mocker.Mock(spec=NamespaceAssets, cmd=cmd)
    assets._connector_metadata_cache = {}
    with OciRegistryClient() as client:
        mocker.patch(f"{MODULE}.get_oci_client", return_value=client)
        send = mocker.patch.object(client, "send_request", side_effect=AssertionError("Unexpected network request"))
        with pytest.raises(ValidationError):
            NamespaceAssets._get_connector_metadata(assets, "Contoso.Custom", "instance", "rg")
        credential.assert_not_called()
        send.assert_not_called()
        assert not assets._connector_metadata_cache


@pytest.mark.parametrize("delimiter", ["#", "?", "\\"])
def test_graph_registry_host_rejected_before_credentials(mocker, acr_context, delimiter):
    from azext_edge.edge.providers.orchestration.resources.dataflow_graphs import DataFlowGraphs

    cmd, credential = acr_context
    graphs = DataFlowGraphs.__new__(DataFlowGraphs)
    endpoint = {"properties": {"host": f"attacker.example{delimiter}.azurecr.io"}}
    nodes = [{"name": "transform", "graphSettings": {"registryEndpointRef": "registry", "artifact": "repo:1.0"}}]
    with OciRegistryClient() as client:
        send = mocker.patch.object(client, "send_request", side_effect=AssertionError("Unexpected network request"))
        with pytest.raises(ValidationError):
            graphs._validate_graph_nodes(
                nodes, lambda _: endpoint, lambda reference: client.fetch_first_layer(reference, cmd=cmd),
            )
        credential.assert_not_called()
        send.assert_not_called()
