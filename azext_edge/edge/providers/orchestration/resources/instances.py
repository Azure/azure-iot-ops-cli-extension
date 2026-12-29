# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

import json
import re
import time
from copy import deepcopy
from contextlib import nullcontext
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
import yaml
from azure.cli.core.azclierror import (
    AzureResponseError,
    InvalidArgumentValueError,
    ValidationError,
)
from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.core.pipeline import PipelineResponse
from azure.core.pipeline.policies import RetryPolicy
from azure.core.rest import HttpResponse as RestHttpResponse
from knack.log import get_logger
from rich import print
from rich.console import Console

from ....util.az_client import (
    DEFAULT_IOTOPS_MGMT_API_VERSION,
    ResourceIdContainer,
    get_clusterconfig_mgmt_client,
    get_connectedk8s_mgmt_client,
    get_extloc_mgmt_client,
    get_iotops_mgmt_client,
    get_keyvault_client,
    get_msi_mgmt_client,
    get_ssc_mgmt_client,
    get_tenant_id,
    parse_resource_id,
    wait_for_terminal_state,
    wait_for_terminal_states,
    IoTOpsMgmtApiVersion,
)
from ....util.common import (
    parse_kvp_nargs,
    should_continue_prompt,
    url_safe_hash_phrase,
)
from ....util.queryable import Queryable
from ....util.id_tools import parse_resource_id as parse_resource_id_dict
from ....util.cloud_config import CloudConfig, build_keyvault_url
from ....util.resource_graph import ResourceGraph
from ..common import (
    AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
    CUSTOM_LOCATIONS_API_VERSION,
    KEYVAULT_CLOUD_API_VERSION,
    IdentityUsageType,
    MANAGED_IDENTITY_API_VERSION,
)
from ..permissions import (
    ROLE_DEF_FORMAT_STR,
    PermissionManager,
    PrincipalType,
    get_ra_user_error_msg,
)
from ..resource_map import IoTOperationsResourceMap
from ..runtime import RuntimeContext, get_runtime_cluster_id, resolve_runtime, resolve_runtime_extension
from ..runtime_profiles import RuntimeIdentity, RuntimeProfile, parse_runtime_version
from ..runtime_catalog import get_runtime_catalog
from ..runtime_requirements import get_runtime_requirements, requested_selections, validate_runtime_requirements

logger = get_logger(__name__)

console = Console()


SPC_RESOURCE_TYPE = "microsoft.secretsynccontroller/azurekeyvaultsecretproviderclasses"
SECRET_SYNC_RESOURCE_TYPE = "microsoft.secretsynccontroller/secretsyncs"
SERVICE_ACCOUNT_DATAFLOW = "aio-dataflow"
SERVICE_ACCOUNT_SECRETSYNC = "aio-ssc-sa"
SERVICE_ACCOUNT_SCHEMA = "adr-schema-registry"
SERVICE_ACCOUNT_EDGE_REGISTRY = "aio-edge-registry"
# AIO core runs the schema registry as aio-edge-registry from 1.6 (chart branches preview/v1.6.x and main).
EDGE_REGISTRY_MIN_VERSION = (1, 6)
SERVICE_ACCOUNT_WASM = "aio-wasm-graph-controller"
KEYVAULT_ROLE_ID_SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
KEYVAULT_ROLE_ID_READER = "21090545-7ca7-4776-b22c-e363652d74d2"
SCHEMA_IDENTITY_FILE_NAME = "identity.json"
# Arguments made only of these characters mean the same thing unquoted in Bash, PowerShell and cmd.
SHELL_NEUTRAL_ARG_PATTERN = re.compile(r"[\w+=:./-]+")

COMPAT_FEAT_KEY_SET = {"mcp.mode", "opcua.mode"}
OIDC_DISCOVERY_PATH = "/.well-known/openid-configuration"
OIDC_DISCOVERY_TIMEOUT_SECONDS = 5
OIDC_DISCOVERY_MAX_RESPONSE_BYTES = 64 * 1024  # cap the response size to 64KB
OIDC_DISCOVERY_CHUNK_SIZE_BYTES = 8 * 1024

IOTOPS_CHILD_RESOURCE_TYPES = {
    "dataflow": "instances/dataflowProfiles/dataflows",
    "dataflow_endpoint": "instances/dataflowEndpoints",
    "dataflow_graph": "instances/dataflowProfiles/dataflowGraphs",
}
SUPPORTED_CHILD_API_VERSIONS = frozenset(
    version.value for version in IoTOpsMgmtApiVersion if not version.value.endswith("-preview")
)


def _format_cli_command(args: List[str]) -> str:
    """
    Format a command that can be pasted into Bash, PowerShell or cmd.

    Arguments outside SHELL_NEUTRAL_ARG_PATTERN are wrapped in double quotes, which all three shells strip.
    The values passed here (Azure names, IDs, URLs and file references) cannot contain the characters that
    double quotes leave active in one of the shells: '"', '$', '`', '%' and '!'.
    """
    return " ".join(arg if SHELL_NEUTRAL_ARG_PATTERN.fullmatch(arg) else f'"{arg}"' for arg in args)


class _InstanceApiNegotiationPolicy(RetryPolicy):
    """Negotiate explicitly rejected JSON instance/child PUTs, not accepted operations."""

    def is_retry(self, settings: dict, response: PipelineResponse) -> bool:
        settings["api_negotiation"] = False
        http_request = response.http_request
        path = urlsplit(http_request.url).path.lower()
        if (
            http_request.method != "PUT"
            or "/providers/microsoft.iotoperations/instances/" not in path
            or not isinstance(http_request.body, (str, bytes, bytearray))
        ):
            return super().is_retry(settings, response)
        if response.http_response.status_code in (400, 404):
            if isinstance(response.http_response, RestHttpResponse):
                response.http_response.read()
            try:
                payload = json.loads(response.http_response.text())
            except (ValueError, UnicodeError):
                return super().is_retry(settings, response)
            error = payload.get("error") if isinstance(payload, dict) else None
            if not isinstance(error, dict) or error.get("code") != "MissingAzureKubernetesMapping":
                return super().is_retry(settings, response)
            url = urlsplit(http_request.url)
            query = parse_qsl(url.query, keep_blank_values=True)
            current_api = dict(query).get("api-version", "")
            if current_api not in SUPPORTED_CHILD_API_VERSIONS:
                return super().is_retry(settings, response)
            older_apis = [version for version in SUPPORTED_CHILD_API_VERSIONS if version < current_api]
            if not older_apis:
                return super().is_retry(settings, response)
            api_version = max(older_apis)
            logger.warning(
                "Custom location rejected the IoT Operations PUT with API %s (MissingAzureKubernetesMapping); "
                "retrying the rejected request with API %s.",
                current_api, api_version,
            )
            http_request.url = urlunsplit((
                url.scheme, url.netloc, url.path,
                urlencode([(key, api_version if key == "api-version" else value) for key, value in query]),
                url.fragment,
            ))
            settings["api_negotiation"] = True
            return True
        return super().is_retry(settings, response)

    def increment(self, settings: dict, response=None, error=None) -> bool:
        if error is None and settings.get("api_negotiation"):
            return True
        settings["api_negotiation"] = False
        return super().increment(settings, response=response, error=error)

    def sleep(self, settings: dict, transport, response=None) -> None:
        if not settings.get("api_negotiation"):
            super().sleep(settings, transport, response=response)


def get_user_msg_warn_ra(prefix: str, principal_id: str, scope: str) -> str:
    return (
        f"{prefix}\n\n"
        f"The user-assigned managed identity principal '{principal_id}' needs\n"
        "'Key Vault Secrets User' and 'Key Vault Reader' or equivalent roles against scope:\n"
        f"'{scope}'\n\n"
        "Please handle this step before continuing."
    )


def get_spc_name(cluster_name: str, resource_group_name: str, instance_name: str) -> str:
    return "spc-ops-" + url_safe_hash_phrase(f"{cluster_name}-{resource_group_name}-{instance_name}")[:7]


def get_fc_name(cluster_name: str, oidc_issuer: str, subject: str) -> str:
    return url_safe_hash_phrase(f"{cluster_name}-{oidc_issuer}-{subject}")[:7]


def get_cred_subject(namespace: str, service_account_name: str):
    return f"system:serviceaccount:{namespace}:{service_account_name}"


def get_schema_service_account(runtime_version: str) -> str:
    # Compare major.minor only: semver orders 1.6.0-preview.N before 1.6.0.
    version = parse_runtime_version(runtime_version)
    if (version.major, version.minor) >= EDGE_REGISTRY_MIN_VERSION:
        return SERVICE_ACCOUNT_EDGE_REGISTRY
    return SERVICE_ACCOUNT_SCHEMA


def oidc_issuers_match(first: str, second: str) -> bool:
    if first == second:
        return True
    return first == f"{second}/" or second == f"{first}/"


def _is_https_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except (AttributeError, ValueError):
        return False
    return parsed.scheme.lower() == "https" and parsed.hostname is not None


def _read_public_discovery_issuer(discovery_url: str, deadline: float) -> Optional[str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        with requests.get(
            discovery_url,
            allow_redirects=False,
            stream=True,
            timeout=remaining,
            verify=True,
        ) as response:
            if response.status_code != 200:
                return None
            # Bound the decoded body since the URL comes from ARM data.
            content = bytearray()
            for chunk in response.iter_content(chunk_size=OIDC_DISCOVERY_CHUNK_SIZE_BYTES):
                if time.monotonic() > deadline:
                    return None
                content.extend(chunk)
                if len(content) > OIDC_DISCOVERY_MAX_RESPONSE_BYTES:
                    return None
            issuer = json.loads(content).get("issuer")
    except Exception:
        logger.debug("Failed to read the OIDC discovery document from '%s'.", discovery_url, exc_info=True)
        return None
    return issuer if isinstance(issuer, str) and issuer else None


def _get_public_discovery_issuer(arm_issuer: str) -> Optional[str]:
    if not _is_https_url(arm_issuer):
        return None
    # Probe the normalized "/.well-known" URL first so a trailing-slash issuer does not spend the
    # shared time budget on the "//.well-known" URL.
    if arm_issuer.endswith("/"):
        discovery_urls = [
            f"{arm_issuer[:-1]}{OIDC_DISCOVERY_PATH}",
            f"{arm_issuer}{OIDC_DISCOVERY_PATH}",
        ]
    else:
        discovery_urls = [f"{arm_issuer}{OIDC_DISCOVERY_PATH}"]

    deadline = time.monotonic() + OIDC_DISCOVERY_TIMEOUT_SECONDS
    for discovery_url in discovery_urls:
        issuer = _read_public_discovery_issuer(discovery_url, deadline)
        if issuer and oidc_issuers_match(arm_issuer, issuer):
            return issuer
    return None


def resolve_oidc_issuer(arm_issuer: str) -> Tuple[str, bool]:
    discovery_issuer = _get_public_discovery_issuer(arm_issuer)

    if discovery_issuer:
        if discovery_issuer != arm_issuer:
            logger.warning(
                "The OIDC issuer reported by ARM '%s' differs from the cluster issuer '%s' by a trailing slash. "
                "The federated identity credential will use the cluster issuer.",
                arm_issuer,
                discovery_issuer,
            )
        return discovery_issuer, True

    logger.warning(
        "Could not verify the OIDC issuer '%s' from this host. The ARM-reported value will be used "
        "for the federated identity credential. This may still work if Microsoft Entra can reach the issuer.",
        arm_issuer,
    )
    return arm_issuer, False


def get_enable_syntax(instance_name: str, resource_group_name: str) -> str:
    return (
        f"Use 'az iot ops secretsync enable -n {instance_name} -g {resource_group_name} "
        "--mi-user-assigned {UA_MI_RESOURCE_ID} --kv-resource-id {KEYVAULT_RESOURCE_ID}'."
    )


class Instances(Queryable):
    def __init__(self, cmd, subscription_id: Optional[str] = None):
        # TODO: make sure this works correctly
        # TODO: longer term pattern?
        super().__init__(cmd=cmd, subscriptions=[subscription_id] if subscription_id else None)
        self.iotops_api_version = DEFAULT_IOTOPS_MGMT_API_VERSION.value
        self._child_api_target: Optional[Tuple[str, str]] = None
        self._child_api_instance: Optional[dict] = None
        self._child_api_location: Optional[str] = None
        self._child_api_capabilities: Dict[str, set] = {}
        self.iotops_mgmt_client = get_iotops_mgmt_client(
            **self._get_client_kwargs(subscription_id=self.subscriptions[0]),
            retry_policy=_InstanceApiNegotiationPolicy(),
        )
        self.msi_mgmt_client = get_msi_mgmt_client(
            **self._get_client_kwargs()
        )
        self.ssc_mgmt_client = get_ssc_mgmt_client(
            **self._get_client_kwargs()
        )
        self.permission_manager = PermissionManager(**self._get_client_kwargs())

    def show(
        self, name: str, resource_group_name: str, show_tree: Optional[bool] = None, resolve_api: bool = False,
    ) -> Optional[dict]:
        result = self.iotops_mgmt_client.instance.get(instance_name=name, resource_group_name=resource_group_name)

        if show_tree:
            self._show_tree(result)
            return

        return result

    def use_runtime_profile(self, profile: RuntimeProfile, instance: dict) -> dict:
        previous_api = self.iotops_api_version
        # Explicit deployment/upgrade profiles must not negotiate a different API.
        self.iotops_mgmt_client = get_iotops_mgmt_client(
            api_version=profile.iotops_api_version,
            **self._get_client_kwargs(subscription_id=self.subscriptions[0]),
        )
        self.iotops_api_version = profile.iotops_api_version
        if previous_api == profile.iotops_api_version:
            return instance
        resource = parse_resource_id(instance["id"])
        return self.iotops_mgmt_client.instance.get(
            instance_name=resource.resource_name, resource_group_name=resource.resource_group_name,
        )

    def _read_child_api_capabilities(self, custom_location_id: str) -> Dict[str, set]:
        resource = parse_resource_id_dict(custom_location_id)
        client = get_extloc_mgmt_client(
            **self._get_client_kwargs(subscription_id=resource["subscription"]),
            retry_total=0, connection_timeout=5, read_timeout=5,
        )
        capabilities: Dict[str, set] = {}
        continuation_links = set()

        def validate_page(response: PipelineResponse) -> None:
            if response.http_response.status_code != 200:
                return
            page = response.http_response.json()
            if not isinstance(page, dict) or not isinstance(page.get("value"), list):
                raise ValueError("Malformed enabled-resource-type page collection.")
            next_link = page.get("nextLink")
            if next_link is not None and (
                not isinstance(next_link, str) or (next_link and not next_link.strip())
            ):
                raise ValueError("Malformed enabled-resource-type continuation link.")
            if next_link:
                if next_link in continuation_links:
                    raise ValueError("Repeated enabled-resource-type continuation link.")
                continuation_links.add(next_link)

        try:
            for enabled_type in client.custom_locations.list_enabled_resource_types(
                resource_group_name=resource["resource_group"], resource_name=resource["name"],
                raw_response_hook=validate_page,
            ):
                if not isinstance(enabled_type, dict) or not isinstance(enabled_type.get("properties"), dict):
                    raise ValueError("Malformed enabled-resource-type properties.")
                metadata_entries = enabled_type["properties"].get("typesMetadata")
                if not isinstance(metadata_entries, list):
                    raise ValueError("Malformed enabled-resource-type metadata collection.")
                for metadata in metadata_entries:
                    if not isinstance(metadata, dict):
                        raise ValueError("Malformed enabled-resource-type metadata entry.")
                    namespace = metadata.get("resourceProviderNamespace")
                    if not isinstance(namespace, str) or not namespace.strip():
                        raise ValueError("Malformed enabled-resource-type provider namespace.")
                    if namespace.lower() != "microsoft.iotoperations":
                        continue
                    resource_type, api_version = metadata.get("resourceType"), metadata.get("apiVersion")
                    if (
                        not isinstance(resource_type, str) or not resource_type.strip()
                        or not isinstance(api_version, str)
                        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:-preview)?", api_version)
                    ):
                        raise ValueError("Malformed IoT Operations resource-type or API-version metadata.")
                    capabilities.setdefault(resource_type.lower(), set()).add(api_version)
        except (
            HttpResponseError, ServiceRequestError, ServiceResponseError,
            KeyError, TypeError, ValueError, AttributeError,
        ) as error:
            raise ValidationError(
                f"Cannot verify IoT Operations API support for custom location '{custom_location_id}'. "
                "Check connectivity and permission to read Microsoft.ExtendedLocation/customLocations/"
                "enabledResourceTypes, then retry. The requested child-resource operation was not sent."
            ) from error
        return capabilities

    def use_child_api(
        self, name: str, resource_group_name: Optional[str], operation_groups: Iterable[str], *,
        instance: Optional[dict] = None,
    ) -> dict:
        if not name or not resource_group_name:
            raise ValidationError("Instance name and resource group are required to select a child-resource API.")
        target = (resource_group_name.lower(), name.lower())
        if instance is None:
            if self._child_api_target == target and self._child_api_instance is not None:
                instance = self._child_api_instance
            else:
                instance = get_iotops_mgmt_client(
                    **self._get_client_kwargs(subscription_id=self.subscriptions[0]),
                ).instance.get(instance_name=name, resource_group_name=resource_group_name)
        extended_location = instance.get("extendedLocation")
        custom_location_id = extended_location.get("name") if isinstance(extended_location, dict) else None
        resource = parse_resource_id_dict(custom_location_id) if isinstance(custom_location_id, str) else {}
        if (
            resource.get("namespace", "").lower() != "microsoft.extendedlocation"
            or resource.get("type", "").lower() != "customlocations"
            or resource.get("children")
            or not all(resource.get(key) for key in ("subscription", "resource_group", "name"))
        ):
            raise ValidationError(
                "Cannot determine instance API compatibility: extendedLocation.name must identify a custom location."
            )
        if self._child_api_location != custom_location_id.lower():
            try:
                capabilities = self._read_child_api_capabilities(custom_location_id)
            except ValidationError:
                logger.debug(
                    "Optional API discovery is unavailable; child PUTs will negotiate only explicit API rejections.",
                    exc_info=True,
                )
                capabilities = {}
            else:
                self._child_api_capabilities = capabilities
                self._child_api_location = custom_location_id.lower()
        else:
            capabilities = self._child_api_capabilities
        required_types = sorted({IOTOPS_CHILD_RESOURCE_TYPES[group].lower() for group in operation_groups})
        compatible = set(SUPPORTED_CHILD_API_VERSIONS)
        for resource_type in required_types:
            compatible.intersection_update(capabilities.get(resource_type, set()))
        if not required_types or (capabilities and not compatible):
            details = "; ".join(
                f"{resource_type}: {', '.join(sorted(capabilities.get(resource_type, set()))) or 'not enabled'}"
                for resource_type in required_types
            )
            raise ValidationError(
                f"No CLI-supported GA API is enabled for all required IoT Operations resource types "
                f"on custom location '{custom_location_id}'. {details}. "
                "Update the CLI or upgrade/repair the AIO extension to provide compatible APIs. "
                "The requested child-resource operation was not sent."
            )
        api_version = max(compatible) if capabilities else DEFAULT_IOTOPS_MGMT_API_VERSION.value
        if api_version != self.iotops_api_version or self._child_api_target is None:
            self.iotops_mgmt_client = get_iotops_mgmt_client(
                api_version=api_version, **self._get_client_kwargs(subscription_id=self.subscriptions[0]),
                retry_policy=_InstanceApiNegotiationPolicy(),
            )
            self.iotops_api_version = api_version
        self._child_api_instance, self._child_api_target = instance, target
        return instance

    def _get_instance_for_write(self, name: str, resource_group_name: str) -> dict:
        return self.show(name=name, resource_group_name=resource_group_name)

    def get_ext_loc(
        self,
        name: str,
        resource_group_name: str,
    ) -> Dict[str, str]:
        return self.show(name=name, resource_group_name=resource_group_name)["extendedLocation"]

    def list(self, resource_group_name: Optional[str] = None) -> Iterable[dict]:
        if resource_group_name:
            return self.iotops_mgmt_client.instance.list_by_resource_group(resource_group_name=resource_group_name)

        return self.iotops_mgmt_client.instance.list_by_subscription()

    def _show_tree(self, instance: dict):
        resource_map = self.get_resource_map(instance)
        with console.status("Working..."):
            resource_map.refresh_resource_state()
        print(resource_map.build_tree(category_color="cyan"))

    def get_associated_cl(self, instance: dict) -> dict:
        return self.resource_client.resources.get_by_id(
            resource_id=instance["extendedLocation"]["name"], api_version=CUSTOM_LOCATIONS_API_VERSION
        )

    def get_runtime_context(
        self, instance: dict, qualification_identities: Iterable[RuntimeIdentity] = (),
        *, allow_unbundled_integration: bool = False, allow_unbundled_dev: bool = False,
    ) -> RuntimeContext:
        """Read the associated runtime using the cluster's subscription, without mutations.

        No global client defaults change. Independent ADR and diagnostic operations need
        not perform this discovery; mutation/capability entry points can opt in explicitly.
        """
        custom_location, cluster_record, extensions = self._get_runtime_records(instance)
        return resolve_runtime(
            instance, custom_location, cluster_record, extensions, qualification_identities,
            allow_unbundled_integration=allow_unbundled_integration,
            allow_unbundled_dev=allow_unbundled_dev,
        )

    def get_installed_extension(self, instance: dict) -> dict:
        """Read the AIO extension backing the instance, without release train or channel checks."""
        return resolve_runtime_extension(instance, *self._get_runtime_records(instance))

    def _get_runtime_records(self, instance: dict) -> Tuple[dict, dict, Iterable[dict]]:
        custom_location = self.get_associated_cl(instance)
        cluster_id = get_runtime_cluster_id(instance, custom_location)
        cluster = parse_resource_id(cluster_id)
        client_kwargs = self._get_client_kwargs(subscription_id=cluster.subscription_id)
        cluster_client = get_connectedk8s_mgmt_client(**client_kwargs)
        extension_client = get_clusterconfig_mgmt_client(**client_kwargs)
        cluster_record = cluster_client.connected_cluster.get(
            resource_group_name=cluster.resource_group_name, cluster_name=cluster.resource_name
        )
        extensions = extension_client.extensions.list(
            resource_group_name=cluster.resource_group_name,
            cluster_rp="Microsoft.Kubernetes",
            cluster_resource_name="connectedClusters",
            cluster_name=cluster.resource_name,
        )
        return custom_location, cluster_record, extensions

    def get_resource_map(self, instance: dict) -> IoTOperationsResourceMap:
        custom_location = self.get_associated_cl(instance)
        resource_id_container = parse_resource_id(custom_location["properties"]["hostResourceId"])

        return IoTOperationsResourceMap(
            cmd=self.cmd,
            cluster_name=resource_id_container.resource_name,
            resource_group_name=resource_id_container.resource_group_name,
            subscription_id=resource_id_container.subscription_id,
            defer_refresh=True,
        )

    def update(
        self,
        name: str,
        resource_group_name: str,
        tags: Optional[Dict[str, str]] = None,
        description: Optional[str] = None,
        features: Optional[List[str]] = None,
        adr_namespace_resource_id: Optional[str] = None,
        spc_resource_id: Optional[str] = None,
        **kwargs: dict,
    ) -> dict:
        if tags is not None and all(
            value is None for value in (description, features, adr_namespace_resource_id, spc_resource_id)
        ):
            status_context = nullcontext() if kwargs.get("no_status") else console.status(
                kwargs.get("status_text", "Working...")
            )
            with status_context:
                return self.iotops_mgmt_client.instance.update(
                    instance_name=name,
                    resource_group_name=resource_group_name,
                    properties={"tags": tags},
                    headers=kwargs.get("headers") or {"CommandName": "iot ops update"},
                )
        instance = deepcopy(
            kwargs.pop("instance", None) or self.show(name=name, resource_group_name=resource_group_name)
        )
        desired_features = parse_feature_kvp_nargs(features, strict=True) if features else None
        requested_arguments = {
            "instance_features": features, "description": description, "tags": tags,
            "adr_namespace_resource_id": adr_namespace_resource_id, "spc_resource_id": spc_resource_id,
        }
        requirements, parameters = get_runtime_requirements("iot ops update", cmd=self.cmd)
        selections = requested_selections(vars(self.cmd).get("runtime_requested_arguments", requested_arguments))
        enable_opcua = (desired_features or {}).get("opcua", {}).get("mode") not in (None, "Disabled")
        profile = None
        connector_version = None
        if enable_opcua or requirements is not None or any(parameter.applies(selections) for parameter in parameters):
            catalog = get_runtime_catalog(CloudConfig(self.cmd).name)
            runtime = self.get_runtime_context(instance, catalog.qualification_identities)
            if enable_opcua:
                runtime.require_ready()
            validate_runtime_requirements("iot ops update", runtime.identity, requested_arguments, cmd=self.cmd)
            if enable_opcua:
                profile = catalog.get(runtime.identity.channel)
                connector_version = profile.require_opcua_connector_version()
        return self._update(
            name=name, resource_group_name=resource_group_name, instance=instance, tags=tags,
            description=description, features=features, adr_namespace_resource_id=adr_namespace_resource_id,
            spc_resource_id=spc_resource_id, connector_version=connector_version, runtime_profile=profile, **kwargs,
        )

    def _update(
        self,
        name: str,
        resource_group_name: str,
        tags: Optional[Dict[str, str]] = None,
        description: Optional[str] = None,
        features: Optional[List[str]] = None,
        adr_namespace_resource_id: Optional[str] = None,
        spc_resource_id: Optional[str] = None,
        connector_version: Optional[str] = None,
        runtime_profile: Optional[RuntimeProfile] = None,
        **kwargs: dict,
    ) -> dict:
        """Write an instance after the caller selects its runtime API and validates the operation."""
        instance = deepcopy(
            kwargs.pop("instance", None) or self.show(name=name, resource_group_name=resource_group_name)
        )
        desired_features = parse_feature_kvp_nargs(features, strict=True) if features else None
        status_text = kwargs.pop("status_text", "Working...")
        no_status = kwargs.pop("no_status", False)
        headers = kwargs.pop("headers", None)
        operation_kwargs = {"headers": headers or {"CommandName": "iot ops update"}}

        if description is not None:
            instance["properties"]["description"] = description

        opcua_backfill_requested = False
        if features:
            current_features: dict = instance["properties"].get("features", {}) or {}
            for component, changes in desired_features.items():
                component_config = current_features.setdefault(component, {}) or {}
                current_features[component] = component_config
                for key, value in changes.items():
                    if key == "settings":
                        component_config["settings"] = {**(component_config.get("settings") or {}), **value}
                    else:
                        component_config[key] = value
            instance["properties"]["features"] = current_features
            requested_opcua_mode = (desired_features.get("opcua") or {}).get("mode")
            # Enabling OPC UA needs the default connector template the create path skips while
            # disabled; running on any enable request also lets a repeat repair a partial attempt.
            opcua_backfill_requested = requested_opcua_mode not in (None, "Disabled")

        if adr_namespace_resource_id:
            instance["properties"]["adrNamespaceRef"] = {"resourceId": adr_namespace_resource_id}

        if spc_resource_id:
            instance["properties"]["defaultSecretProviderClassRef"] = {"resourceId": spc_resource_id}

        if tags or tags == {}:
            instance["tags"] = tags

        # Discover the complete backfill before changing the instance. A failed
        # list must not leave OPC UA enabled without its required template.
        connector_templates = None
        backfill_needed, repair_name = False, None
        if opcua_backfill_requested:
            from .connector_templates import ConnectorTemplates

            connector_templates = ConnectorTemplates(self.cmd, instances=self)
            backfill_needed, repair_name = connector_templates.check_default_opcua_template_needed(
                instance_name=name, resource_group_name=resource_group_name
            )
            if backfill_needed and not connector_version:
                raise ValidationError(
                    "OPC UA backfill requires a reviewed connector version before updating the instance."
                )

        status_context = nullcontext() if no_status else console.status(status_text)
        with status_context:
            poller = self.iotops_mgmt_client.instance.begin_create_or_update(
                instance_name=name,
                resource_group_name=resource_group_name,
                resource=instance,
                **operation_kwargs,
            )
            result = wait_for_terminal_state(poller, **kwargs)
            if backfill_needed:
                connector_templates.create_default_opcua_template(
                    resource_group_name=resource_group_name,
                    instance_name=name,
                    connector_version=connector_version,
                    template_name=repair_name,
                    headers=headers,
                    no_status=True,
                    runtime_profile=runtime_profile,
                )
            return result

    def remove_mi_user_assigned(
        self,
        name: str,
        resource_group_name: str,
        mi_user_assigned: str,
        federated_credential_name: Optional[str] = None,
        **kwargs,
    ):
        mi_resource_id_container = parse_resource_id(mi_user_assigned)
        instance = self._get_instance_for_write(name=name, resource_group_name=resource_group_name)

        # TODO - @digimaun
        # cluster_resource = self.get_resource_map(instance).connected_cluster.resource
        # custom_location = self.get_associated_cl(instance)
        # namespace = custom_location["properties"]["namespace"]
        # oidc_issuer = self._ensure_oidc_issuer(cluster_resource)

        # cred_subject = get_cred_subject(namespace=namespace, service_account_name=SERVICE_ACCOUNT_DATAFLOW)
        # if not federated_credential_name:
        #     federated_credential_name = get_fc_name(
        #         cluster_name=cluster_resource["name"],
        #         oidc_issuer=oidc_issuer,
        #         subject=cred_subject,
        #     )
        # TODO - @digimaun
        if federated_credential_name:
            self.unfederate_msi(mi_resource_id_container, federated_credential_name)

        identity: dict = instance.get("identity", {})
        if not identity:
            raise ValidationError("No identities are associated with the instance.")

        if mi_user_assigned not in identity.get("userAssignedIdentities", {}):
            raise ValidationError(
                f"The identity '{mi_resource_id_container.resource_name}' is not associated with the instance."
            )

        del identity["userAssignedIdentities"][mi_user_assigned]

        # Check if we deleted them all.
        if not identity["userAssignedIdentities"]:
            identity["type"] = "None"

        instance["identity"] = identity
        return self._update(name=name, resource_group_name=resource_group_name, instance=instance, **kwargs)

    def _get_schema_service_account(self, instance: dict, name: str) -> str:
        # Only the installed version matters, so release train and channel are not validated here.
        properties = self.get_installed_extension(instance).get("properties") or {}
        version = properties.get("currentVersion")
        if not version:
            raise ValidationError("The AIO extension currentVersion is missing.")
        logger.debug(
            "Detected AIO version '%s' (train '%s') for instance '%s'.", version, properties.get("releaseTrain"), name
        )
        return get_schema_service_account(version)

    def _get_schema_manual_steps(
        self,
        instance: dict,
        namespace: str,
        oidc_issuer: str,
        federated_credential_name: Optional[str],
        cluster_name: str,
        mi_user_assigned: str,
        mi_resource_id_container: ResourceIdContainer,
        principal_id: str,
        skip_sr_ra: Optional[bool],
        custom_sr_role_id: Optional[str],
    ) -> str:
        subject = get_cred_subject(namespace, SERVICE_ACCOUNT_EDGE_REGISTRY)
        fc_name = federated_credential_name or get_fc_name(
            cluster_name=cluster_name, oidc_issuer=oidc_issuer, subject=subject
        )
        # Same identity payload that add_mi_user_assigned writes, without read-only fields.
        current = instance.get("identity") or {}
        if current.get("type") in (None, "None"):
            current = {"type": "UserAssigned"}
        identity = {
            "type": current["type"],
            "userAssignedIdentities": {
                **{key: {} for key in current.get("userAssignedIdentities") or {}}, mi_user_assigned: {}
            },
        }
        create_credential = _format_cli_command(
            [
                "az", "identity", "federated-credential", "create",
                "--subscription", mi_resource_id_container.subscription_id,
                "-g", mi_resource_id_container.resource_group_name,
                "--identity-name", mi_resource_id_container.resource_name,
                "-n", fc_name,
                "--issuer", oidc_issuer,
                "--subject", subject,
                "--audiences", "api://AzureADTokenExchange",
            ]
        )
        # The identity JSON is read from a file because Bash, PowerShell and cmd quote inline JSON differently.
        update_instance = _format_cli_command(
            [
                "az", "rest", "--method", "patch",
                "--url", f"{instance['id']}?api-version={self.iotops_api_version}",
                "--body", f"@{SCHEMA_IDENTITY_FILE_NAME}",
            ]
        )
        steps = [
            create_credential,
            f"Save this JSON as '{SCHEMA_IDENTITY_FILE_NAME}' in the current folder, then run the next command:",
            json.dumps({"identity": identity}, separators=(",", ":")),
            update_instance,
        ]
        schema_registry_id = instance.get("properties", {}).get("schemaRegistryRef", {}).get("resourceId")
        if not skip_sr_ra and schema_registry_id:
            steps.append(
                _format_cli_command(
                    [
                        "az", "role", "assignment", "create",
                        "--assignee-object-id", principal_id,
                        "--assignee-principal-type", "ServicePrincipal",
                        "--role", custom_sr_role_id or AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
                        "--scope", schema_registry_id,
                    ]
                )
            )
        return (
            "Resolve the error and retry, or run these commands. On AIO 1.5 and earlier, replace "
            f"'{SERVICE_ACCOUNT_EDGE_REGISTRY}' with '{SERVICE_ACCOUNT_SCHEMA}' in the subject.\n  "
            + "\n  ".join(steps)
        )

    def _warn_unused_schema_credential(
        self, mi_resource_id_container: ResourceIdContainer, oidc_issuer: str, namespace: str
    ):
        try:
            stale_cred = self._find_federated_cred(
                mi_resource_id_container=mi_resource_id_container,
                issuer_url=oidc_issuer,
                subject=get_cred_subject(namespace, SERVICE_ACCOUNT_SCHEMA),
                match_trailing_slash=True,
            )
        except AzureError as ex:
            logger.debug("Unable to check for an unused schema registry federated credential: %s", ex)
            return
        if stale_cred:
            delete_command = _format_cli_command(
                [
                    "az", "identity", "federated-credential", "delete",
                    "--subscription", mi_resource_id_container.subscription_id,
                    "-g", mi_resource_id_container.resource_group_name,
                    "--identity-name", mi_resource_id_container.resource_name,
                    "-n", stale_cred["name"],
                    "--yes",
                ]
            )
            logger.warning(
                "Identity '%s' still has federated credential '%s' for service account '%s', which AIO 1.6 and "
                "later do not use. To remove it, run: %s",
                mi_resource_id_container.resource_name,
                stale_cred["name"],
                SERVICE_ACCOUNT_SCHEMA,
                delete_command,
            )

    def add_mi_user_assigned(
        self,
        name: str,
        resource_group_name: str,
        mi_user_assigned: str,
        usage_type: str,
        federated_credential_name: Optional[str] = None,
        use_self_hosted_issuer: Optional[bool] = None,
        skip_sr_ra: Optional[bool] = None,
        custom_sr_role_id: Optional[str] = None,
        **kwargs,
    ):
        """
        Responsible for federating and building the instance identity object.
        """
        mi_resource_id_container = parse_resource_id(mi_user_assigned)
        instance = self._get_instance_for_write(name=name, resource_group_name=resource_group_name)
        mi_resource = self.resource_client.resources.get_by_id(
            resource_id=mi_resource_id_container.resource_id, api_version=MANAGED_IDENTITY_API_VERSION
        )

        cluster_resource = self.get_resource_map(instance).connected_cluster.resource
        oidc_issuer = self._ensure_oidc_issuer(cluster_resource, use_self_hosted_issuer)
        custom_location = self.get_associated_cl(instance)
        namespace = custom_location["properties"]["namespace"]

        if usage_type == IdentityUsageType.SCHEMA.value:
            try:
                service_account_name = self._get_schema_service_account(instance, name)
            except (ValidationError, AzureError) as ex:
                manual_steps = self._get_schema_manual_steps(
                    instance=instance,
                    namespace=namespace,
                    oidc_issuer=oidc_issuer,
                    federated_credential_name=federated_credential_name,
                    cluster_name=cluster_resource["name"],
                    mi_user_assigned=mi_user_assigned,
                    mi_resource_id_container=mi_resource_id_container,
                    principal_id=mi_resource["properties"]["principalId"],
                    skip_sr_ra=skip_sr_ra,
                    custom_sr_role_id=custom_sr_role_id,
                )
                raise ValidationError(
                    f"Unable to determine the AIO version of instance '{name}', which is needed to select the "
                    f"schema registry service account.\nError: {ex}\n\n{manual_steps}"
                ) from ex
        elif usage_type == IdentityUsageType.WASM_GRAPH.value:
            service_account_name = SERVICE_ACCOUNT_WASM
        else:
            service_account_name = SERVICE_ACCOUNT_DATAFLOW

        cred_subject = get_cred_subject(namespace=namespace, service_account_name=service_account_name)

        if not federated_credential_name:
            federated_credential_name = get_fc_name(
                cluster_name=cluster_resource["name"],
                oidc_issuer=oidc_issuer,
                subject=cred_subject,
            )
        self.federate_msi(
            mi_resource_id_container,
            oidc_issuer=oidc_issuer,
            subject=cred_subject,
            federated_credential_name=federated_credential_name,
        )
        identity: dict = instance.get("identity", {})
        if not identity or identity.get("type") == "None":
            identity["type"] = "UserAssigned"
            identity["userAssignedIdentities"] = {}
        identity["userAssignedIdentities"][mi_user_assigned] = {}

        instance["identity"] = identity
        updated_instance = self._update(name=name, resource_group_name=resource_group_name, instance=instance, **kwargs)
        if usage_type != IdentityUsageType.SCHEMA.value:
            return updated_instance

        if skip_sr_ra:
            role_note = " Role assignment was skipped; make sure the identity can access the schema registry."
        else:
            role_note = ""
            self._apply_schema_registry_role(instance, mi_resource, mi_resource_id_container, custom_sr_role_id)
        logger.warning(
            "Federated the identity with schema registry service account '%s'.%s The change may take several "
            "minutes to apply. If the schema registry does not pick up the identity, restart it with "
            "'kubectl rollout restart statefulset %s -n %s'.",
            service_account_name,
            role_note,
            service_account_name,
            namespace,
        )
        if service_account_name == SERVICE_ACCOUNT_EDGE_REGISTRY:
            self._warn_unused_schema_credential(mi_resource_id_container, oidc_issuer, namespace)
        return updated_instance

    def _apply_schema_registry_role(
        self,
        instance: dict,
        mi_resource: dict,
        mi_resource_id_container: ResourceIdContainer,
        custom_sr_role_id: Optional[str] = None,
    ):
        schema_registry_id = instance.get("properties", {}).get("schemaRegistryRef", {}).get("resourceId")
        if not schema_registry_id:
            logger.warning("There is no schema registry associated with the instance.")
            return

        try:
            schema_registry_id_parts = parse_resource_id(schema_registry_id)
            self.permission_manager.apply_role_assignment(
                scope=schema_registry_id,
                principal_id=mi_resource["properties"]["principalId"],
                role_def_id=custom_sr_role_id
                or ROLE_DEF_FORMAT_STR.format(
                    subscription_id=schema_registry_id_parts.subscription_id,
                    role_id=AZURE_DEVICE_REGISTRY_ADMINISTRATOR_ROLE_ID,
                ),
                principal_type=PrincipalType.SERVICE_PRINCIPAL.value,
            )
        except HttpResponseError as http_exc:
            raise AzureResponseError(
                get_ra_user_error_msg(
                    error_str=str(http_exc),
                    sp_name=mi_resource_id_container.resource_name,
                    sp_id=mi_resource["properties"]["principalId"],
                    expected_role=custom_sr_role_id
                    if custom_sr_role_id
                    else "Azure Device Registry Administrator",
                    scope=schema_registry_id,
                )
            )

    def enable_secretsync(
        self,
        name: str,
        resource_group_name: str,
        mi_user_assigned: str,
        keyvault_resource_id: str,
        federated_credential_name: Optional[str] = None,
        spc_name: Optional[str] = None,
        skip_role_assignments: bool = False,
        use_self_hosted_issuer: Optional[bool] = None,
        custom_role_id: Optional[str] = None,
        tags: Optional[dict] = None,
        **kwargs,
    ):
        # TODO: add unit test
        mi_resource_id_container = parse_resource_id(mi_user_assigned)
        keyvault_resource_id_container = parse_resource_id(keyvault_resource_id)
        instance = self._get_instance_for_write(name=name, resource_group_name=resource_group_name)
        with console.status("Working...") as status:
            # TODO
            self.resource_client.resources.get_by_id(
                resource_id=keyvault_resource_id_container.resource_id, api_version=KEYVAULT_CLOUD_API_VERSION
            )
            # TODO - @digimaun
            self.msi_mgmt_client._config.subscription_id = mi_resource_id_container.subscription_id
            mi_user_assigned: dict = self.msi_mgmt_client.user_assigned_identities.get(
                resource_group_name=mi_resource_id_container.resource_group_name,
                resource_name=mi_resource_id_container.resource_name,
            )
            if not skip_role_assignments:
                self._attempt_keyvault_role_assignments(
                    keyvault_resource_id_container=keyvault_resource_id_container,
                    mi_user_assigned=mi_user_assigned,
                    custom_role_id=custom_role_id,
                )

            resource_map = self.get_resource_map(instance)
            cluster_resource = resource_map.connected_cluster.resource
            custom_location = self.get_associated_cl(instance)
            namespace = custom_location["properties"]["namespace"]
            cred_subject = get_cred_subject(namespace=namespace, service_account_name=SERVICE_ACCOUNT_SECRETSYNC)
            arm_oidc_issuer = self._ensure_oidc_issuer(cluster_resource, use_self_hosted_issuer)
            oidc_issuer, issuer_verified = resolve_oidc_issuer(arm_issuer=arm_oidc_issuer)

            secretsync_resources = resource_map.connected_cluster.get_cl_resources_by_type(
                custom_location_id=instance["extendedLocation"]["name"],
                resource_types={SPC_RESOURCE_TYPE, SECRET_SYNC_RESOURCE_TYPE},
            )
            if secretsync_resources:
                if issuer_verified:
                    self._repair_federated_cred_issuer(
                        mi_resource_id_container=mi_resource_id_container,
                        issuer_url=oidc_issuer,
                        subject=cred_subject,
                    )
                status.stop()
                logger.warning(
                    f"Instance '{instance['name']}' already has associated secret sync resources.\n"
                    f"Use 'az iot ops secretsync list -n {instance['name']} -g {resource_group_name}' for details."
                )
                return

            if not federated_credential_name:
                federated_credential_name = get_fc_name(
                    cluster_name=cluster_resource["name"],
                    oidc_issuer=oidc_issuer,
                    subject=cred_subject,
                )
            self.federate_msi(
                mi_resource_id_container=mi_resource_id_container,
                oidc_issuer=oidc_issuer,
                subject=cred_subject,
                federated_credential_name=federated_credential_name,
            )
            spc_kwargs = {}
            if tags:
                spc_kwargs["tags"] = tags
            spc_poller = self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.begin_create_or_update(
                resource_group_name=resource_group_name,
                azure_key_vault_secret_provider_class_name=spc_name
                or get_spc_name(
                    cluster_name=cluster_resource["name"],
                    resource_group_name=resource_group_name,
                    instance_name=instance["name"],
                ),
                resource={
                    "location": cluster_resource["location"],
                    "extendedLocation": instance["extendedLocation"],
                    "properties": {
                        "clientId": mi_user_assigned["properties"]["clientId"],
                        "keyvaultName": keyvault_resource_id_container.resource_name,
                        "tenantId": get_tenant_id(),
                    },
                    **spc_kwargs,
                },
            )
            result_spc = wait_for_terminal_state(spc_poller, **kwargs)
        instance["properties"]["defaultSecretProviderClassRef"] = {"resourceId": result_spc["id"]}
        self._update(
            name=name,
            resource_group_name=resource_group_name,
            instance=instance,
            status_text="Associating identity with instance...",
            **kwargs,
        )
        return result_spc

    def list_secretsync(self, name: str, resource_group_name: str) -> Optional[List[dict]]:
        # TODO: add unit test
        with console.status("Working..."):
            instance = self.show(name=name, resource_group_name=resource_group_name)
            resource_map = self.get_resource_map(instance)
            secretsync_resources = resource_map.connected_cluster.get_cl_resources_by_type(
                custom_location_id=instance["extendedLocation"]["name"],
                resource_types={SPC_RESOURCE_TYPE, SECRET_SYNC_RESOURCE_TYPE},
                show_properties=True,
            )
            result = secretsync_resources.get(SPC_RESOURCE_TYPE, [])
            result.extend(secretsync_resources.get(SECRET_SYNC_RESOURCE_TYPE, []))
            if result:
                return result
        logger.warning(f"No secret sync resources found.\n{get_enable_syntax(name, resource_group_name)}")

    def disable_secretsync(
        self,
        name: str,
        resource_group_name: str,
        confirm_yes: Optional[bool] = None,
        **kwargs,
    ):
        should_bail = not should_continue_prompt(confirm_yes=confirm_yes)
        if should_bail:
            return

        instance = self._get_instance_for_write(name=name, resource_group_name=resource_group_name)
        # remove the default secret provider class reference
        default_spc_ref = instance["properties"].pop("defaultSecretProviderClassRef", None)
        if default_spc_ref:
            self._update(
                name=name,
                resource_group_name=resource_group_name,
                instance=instance,
                status_text="Disassociating secret provider class from instance...",
                **kwargs,
            )

        resource_map = self.get_resource_map(instance)
        secretsync_resources = resource_map.connected_cluster.get_cl_resources_by_type(
            custom_location_id=instance["extendedLocation"]["name"],
            resource_types={SPC_RESOURCE_TYPE, SECRET_SYNC_RESOURCE_TYPE},
        )
        if not secretsync_resources:
            logger.warning(f"No secret sync resources found.\n{get_enable_syntax(name, resource_group_name)}")
            return

        with console.status("Deleting secret sync resources..."):
            secretsyncs = secretsync_resources.get(SECRET_SYNC_RESOURCE_TYPE, [])
            if secretsyncs:
                wait_for_terminal_states(
                    *[
                        self.ssc_mgmt_client.secret_syncs.begin_delete(
                            resource_group_name=resource["resourceGroup"],
                            secret_sync_name=resource["name"],
                        )
                        for resource in secretsyncs
                    ],
                    **kwargs,
                )
            spcs = secretsync_resources.get(SPC_RESOURCE_TYPE, [])
            if spcs:
                wait_for_terminal_states(
                    *[
                        self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.begin_delete(
                            resource_group_name=resource["resourceGroup"],
                            azure_key_vault_secret_provider_class_name=resource["name"],
                        )
                        for resource in spcs
                    ],
                    **kwargs,
                )

    def get_default_spc(self, instance_name: str, resource_group_name: str) -> dict:
        instance = self.show(name=instance_name, resource_group_name=resource_group_name)
        default_spc_resource_id = instance["properties"].get("defaultSecretProviderClassRef", {}).get("resourceId")
        if not default_spc_resource_id:
            raise ValidationError(f"Secret sync not enabled.\n{get_enable_syntax(instance_name, resource_group_name)}")
        parsed_resource_id = parse_resource_id(default_spc_resource_id)
        return self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.get(
            resource_group_name=parsed_resource_id.resource_group_name,
            azure_key_vault_secret_provider_class_name=parsed_resource_id.resource_name,
        )

    def set_secretsync_secret(
        self,
        name: str,
        resource_group_name: str,
        secret_sync_name: str,
        secret_map: List[str],
        **kwargs,
    ) -> dict:
        with console.status("Working..."):
            # Step 1: Resolve the instance's defaultSecretProviderClassRef → fetch the SPC
            spc = self.get_default_spc(instance_name=name, resource_group_name=resource_group_name)
            spc_name = spc["name"]
            spc_properties = spc.get("properties", {})
            keyvault_name = spc_properties.get("keyvaultName")

            # Parse secret_map into akv_name=target_key pairs
            secret_mappings = []
            for entry in secret_map:
                if "=" not in entry:
                    raise InvalidArgumentValueError(
                        f"Invalid --secret-map format: '{entry}'. Expected format: <akv-name>=<target-key>."
                    )
                akv_name, _, target_key = entry.partition("=")
                if not akv_name or not target_key:
                    raise InvalidArgumentValueError(
                        f"Invalid --secret-map format: '{entry}'. Both <akv-name> and <target-key> are required."
                    )
                secret_mappings.append({"akv_name": akv_name, "target_key": target_key})

            # Step 2: Discover the vault's subscription, but never let the query result choose the endpoint.
            cloud_config = CloudConfig(self.cmd)
            vault_url = build_keyvault_url(keyvault_name, cloud_config.keyvault_dns_suffix)
            graph = ResourceGraph(cmd=self.cmd)
            kv_query_result = graph.query_resources(
                query=(
                    "Resources | where type =~ 'microsoft.keyvault/vaults'"
                    f" | where name =~ '{keyvault_name}' | project vaultUri = properties.vaultUri, subscriptionId"
                ),
            )
            kv_data = kv_query_result.get("data", [])
            if not kv_data:
                raise InvalidArgumentValueError(
                    f"Key Vault '{keyvault_name}' not found. "
                    "Ensure it exists and is accessible."
                )
            kv_result = kv_data[0]
            reported_uri = kv_result.get("vaultUri") if isinstance(kv_result, dict) else None
            if (
                not isinstance(reported_uri, str)
                or not reported_uri.isascii()
                or reported_uri.lower().removesuffix("/") != vault_url.lower().removesuffix("/")
            ):
                raise ValidationError(f"Resource Graph returned an unexpected URL for Key Vault '{keyvault_name}'.")
            kv_subscription_id = kv_result["subscriptionId"]

            keyvault_client = get_keyvault_client(
                subscription_id=kv_subscription_id,
                keyvault_scope=cloud_config.keyvault_scope,
            )
            for mapping in secret_mappings:
                try:
                    secret_response = keyvault_client.get_secret(
                        vault_base_url=vault_url,
                        secret_name=mapping["akv_name"],
                        secret_version="",
                    )
                    tags = secret_response.get("tags") or {}
                    mapping["needs_hex_encoding"] = tags.get("file-encoding", "").lower() == "hex"
                except ResourceNotFoundError as e:
                    akv_name = mapping["akv_name"]
                    raise InvalidArgumentValueError(
                        f"AKV secret '{akv_name}' not found in Key Vault '{keyvault_name}'. "
                        "The secret must exist in the Key Vault before it can be synced."
                    ) from e

            # Step 3: Add each akv_name to SPC objects YAML (skip if already present)
            spc_objects = spc_properties.get("objects", "")
            if spc_objects:
                objects_obj = yaml.safe_load(spc_objects)
            else:
                objects_obj = {"array": []}

            existing_object_names = set()
            for entry in objects_obj.get("array", []):
                entry_obj = yaml.safe_load(entry)
                if entry_obj and "objectName" in entry_obj:
                    existing_object_names.add(entry_obj["objectName"])

            for mapping in secret_mappings:
                if mapping["akv_name"] not in existing_object_names:
                    secret_entry = {
                        "objectName": mapping["akv_name"],
                        "objectType": "secret",
                    }
                    if mapping.get("needs_hex_encoding"):
                        secret_entry["objectEncoding"] = "hex"
                    entry_text = yaml.safe_dump(secret_entry, indent=6)
                    objects_obj["array"].append(entry_text)
                    existing_object_names.add(mapping["akv_name"])

            spc["properties"]["objects"] = yaml.safe_dump(objects_obj, indent=6).replace("\n- |", "\n    - |")

            # Step 4: Update the SPC via ARM
            spc_poller = self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.begin_create_or_update(
                resource_group_name=resource_group_name,
                azure_key_vault_secret_provider_class_name=spc_name,
                resource=spc,
            )
            wait_for_terminal_state(spc_poller, **kwargs)

            # Step 5: Create or update the SecretSync resource
            try:
                secret_sync = self.ssc_mgmt_client.secret_syncs.get(
                    resource_group_name=resource_group_name,
                    secret_sync_name=secret_sync_name,
                )
            except ResourceNotFoundError:
                secret_sync = None

            if secret_sync:
                # Merge new entries into existing SecretSync (add if sourcePath+targetKey pair doesn't exist)
                existing_mapping = secret_sync.get("properties", {}).get("objectSecretMapping", [])
                existing_pairs = {(m["sourcePath"], m["targetKey"]) for m in existing_mapping}
                for mapping in secret_mappings:
                    pair = (mapping["akv_name"], mapping["target_key"])
                    if pair not in existing_pairs:
                        existing_mapping.append({
                            "sourcePath": mapping["akv_name"],
                            "targetKey": mapping["target_key"],
                        })
                        existing_pairs.add(pair)
                secret_sync["properties"]["objectSecretMapping"] = existing_mapping
            else:
                # Create new SecretSync resource
                secret_sync = {
                    "location": spc["location"],
                    "extendedLocation": spc["extendedLocation"],
                    "properties": {
                        "kubernetesSecretType": "Opaque",
                        "secretProviderClassName": spc_name,
                        "serviceAccountName": SERVICE_ACCOUNT_SECRETSYNC,
                        "objectSecretMapping": [
                            {
                                "sourcePath": mapping["akv_name"],
                                "targetKey": mapping["target_key"],
                            }
                            for mapping in secret_mappings
                        ],
                    },
                }

            ss_poller = self.ssc_mgmt_client.secret_syncs.begin_create_or_update(
                resource_group_name=resource_group_name,
                secret_sync_name=secret_sync_name,
                resource=secret_sync,
            )
            return wait_for_terminal_state(ss_poller, **kwargs)

    def list_secretsync_secrets(
        self,
        name: str,
        resource_group_name: str,
        secret_sync_name: str,
    ) -> List[dict]:
        with console.status("Working..."):
            # Validate secret sync is enabled on the instance
            self.get_default_spc(instance_name=name, resource_group_name=resource_group_name)

            secret_sync = self.ssc_mgmt_client.secret_syncs.get(
                resource_group_name=resource_group_name,
                secret_sync_name=secret_sync_name,
            )
            mappings = secret_sync.get("properties", {}).get("objectSecretMapping") or []
            if not mappings:
                logger.warning(f"No secrets found in SecretSync '{secret_sync_name}'.")
            return mappings

    def remove_secretsync_secret(
        self,
        name: str,
        resource_group_name: str,
        secret_sync_name: str,
        secret_name: str,
        confirm_yes: Optional[bool] = None,
        **kwargs,
    ) -> Optional[dict]:
        should_bail = not should_continue_prompt(confirm_yes=confirm_yes)
        if should_bail:
            return

        with console.status("Working...") as status:
            # Step 1: Fetch the named SecretSync
            secret_sync = self.ssc_mgmt_client.secret_syncs.get(
                resource_group_name=resource_group_name,
                secret_sync_name=secret_sync_name,
            )
            mappings = secret_sync.get("properties", {}).get("objectSecretMapping", [])
            spc_class_name = secret_sync.get("properties", {}).get("secretProviderClassName", "")

            # Find and remove the entries whose sourcePath == secret_name
            new_mappings = [m for m in mappings if m["sourcePath"] != secret_name]
            if len(new_mappings) == len(mappings):
                raise InvalidArgumentValueError(
                    f"Secret '{secret_name}' not found in SecretSync '{secret_sync_name}'."
                )

            # Step 2: Ref-count guard — check if any OTHER SecretSync referencing the same SPC
            #         still uses this secret. Done BEFORE modifying the target SecretSync to
            #         avoid ARG eventual consistency issues.
            instance = self.show(name=name, resource_group_name=resource_group_name)
            resource_map = self.get_resource_map(instance)
            all_secretsyncs = resource_map.connected_cluster.get_cl_resources_by_type(
                custom_location_id=instance["extendedLocation"]["name"],
                resource_types={SECRET_SYNC_RESOURCE_TYPE},
                show_properties=True,
            )

            still_referenced = False
            for ss in all_secretsyncs.get(SECRET_SYNC_RESOURCE_TYPE, []):
                # Skip the target SecretSync — we only care about other consumers
                if ss.get("name") == secret_sync_name:
                    continue
                # Only consider SecretSyncs that reference the same SPC
                if ss.get("properties", {}).get("secretProviderClassName") != spc_class_name:
                    continue
                ss_mappings = ss.get("properties", {}).get("objectSecretMapping", [])
                for m in ss_mappings:
                    if m.get("sourcePath") == secret_name:
                        still_referenced = True
                        break
                if still_referenced:
                    break

            # Step 3: Modify or delete the SecretSync
            modified_secret_sync = None
            if len(new_mappings) == 0:
                # ARM API doesn't allow empty objectSecretMapping — delete the entire SecretSync
                status.update(
                    f"Removing SecretSync resource '{secret_sync_name}', as no secrets left..."
                )
                ss_poller = self.ssc_mgmt_client.secret_syncs.begin_delete(
                    resource_group_name=resource_group_name,
                    secret_sync_name=secret_sync_name,
                )
                wait_for_terminal_state(ss_poller, **kwargs)
            else:
                # Update SecretSync with the entry removed
                secret_sync["properties"]["objectSecretMapping"] = new_mappings
                status.update(
                    f"Removing secret reference in SecretSync resource '{secret_sync_name}'..."
                )
                ss_poller = self.ssc_mgmt_client.secret_syncs.begin_create_or_update(
                    resource_group_name=resource_group_name,
                    secret_sync_name=secret_sync_name,
                    resource=secret_sync,
                )
                modified_secret_sync = wait_for_terminal_state(ss_poller, **kwargs)

            # Step 4: Only remove from SPC if no other SecretSync (using the same SPC) references this secret
            if not still_referenced:
                spc = self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.get(
                    resource_group_name=resource_group_name,
                    azure_key_vault_secret_provider_class_name=spc_class_name,
                )
                spc_properties = spc.get("properties", {})
                spc_objects = spc_properties.get("objects", "")

                if spc_objects:
                    objects_obj = yaml.safe_load(spc_objects)
                    original_len = len(objects_obj.get("array", []))
                    objects_obj["array"] = [
                        entry for entry in objects_obj.get("array", [])
                        if yaml.safe_load(entry).get("objectName") != secret_name
                    ]

                    if len(objects_obj.get("array", [])) < original_len:
                        if not objects_obj["array"]:
                            spc["properties"].pop("objects", None)
                        else:
                            spc["properties"]["objects"] = yaml.safe_dump(
                                objects_obj, indent=6
                            ).replace("\n- |", "\n    - |")

                        spc_poller = (
                            self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.begin_create_or_update(
                                resource_group_name=resource_group_name,
                                azure_key_vault_secret_provider_class_name=spc["name"],
                                resource=spc,
                            )
                        )
                        wait_for_terminal_state(spc_poller, **kwargs)

        return modified_secret_sync

    def find_existing_resources(
        self,
        cl_resources: List[dict],
        resource_type: str,
        resource_name: Optional[str] = None,
    ) -> Optional[List[dict]]:
        resources = []
        if not cl_resources:
            raise ResourceNotFoundError(
                "No custom location resources found associated with the IoT Operations deployment."
            )

        for resource in cl_resources:
            resource_id_container = parse_resource_id(resource["id"])
            cl_resource_name = resource_id_container.resource_name

            # Ensure both type and name (if specified) match the resource
            is_name_matched = resource_name is None or cl_resource_name == resource_name
            is_type_matched = resource["type"].lower() == resource_type

            if is_type_matched and is_name_matched:
                if resource_type == SPC_RESOURCE_TYPE:
                    resources.append(
                        self.ssc_mgmt_client.azure_key_vault_secret_provider_classes.get(
                            resource_group_name=resource_id_container.resource_group_name,
                            azure_key_vault_secret_provider_class_name=resource_id_container.resource_name,
                        )
                    )
                elif resource_type == SECRET_SYNC_RESOURCE_TYPE:
                    resources.append(
                        self.ssc_mgmt_client.secret_syncs.get(
                            resource_group_name=resource_id_container.resource_group_name,
                            secret_sync_name=resource_id_container.resource_name,
                        )
                    )
        return resources

    def _attempt_keyvault_role_assignments(
        self,
        keyvault_resource_id_container: ResourceIdContainer,
        mi_user_assigned: dict,
        custom_role_id: Optional[str] = None,
    ):
        """
        Error must be thrown when role assignment fails.
        """
        target_role_def_ids = []
        if custom_role_id:
            target_role_def_ids.append(custom_role_id)

        if not target_role_def_ids:
            target_role_def_ids.append(
                ROLE_DEF_FORMAT_STR.format(
                    subscription_id=keyvault_resource_id_container.subscription_id,
                    role_id=KEYVAULT_ROLE_ID_SECRETS_USER,
                )
            )
            target_role_def_ids.append(
                ROLE_DEF_FORMAT_STR.format(
                    subscription_id=keyvault_resource_id_container.subscription_id,
                    role_id=KEYVAULT_ROLE_ID_READER,
                )
            )

        try:
            for role_def_id in target_role_def_ids:
                self.permission_manager.apply_role_assignment(
                    scope=keyvault_resource_id_container.resource_id,
                    principal_id=mi_user_assigned["properties"]["principalId"],
                    role_def_id=role_def_id,
                    principal_type=PrincipalType.SERVICE_PRINCIPAL.value,
                )
        except HttpResponseError as http_exc:
            raise ValidationError(
                get_user_msg_warn_ra(
                    prefix=f"Role assignment failure:\n{str(http_exc.error.message)}.",
                    principal_id=mi_user_assigned["properties"]["principalId"],
                    scope=keyvault_resource_id_container.resource_id,
                )
            )

    def _ensure_oidc_issuer(self, cluster_resource: dict, use_self_hosted_issuer: Optional[bool] = None) -> str:
        enabled_oidc = cluster_resource["properties"].get("oidcIssuerProfile", {}).get("enabled", False)
        enabled_wlif = (
            cluster_resource["properties"].get("securityProfile", {}).get("workloadIdentity", {}).get("enabled", False)
        )

        error = f"The connected cluster '{cluster_resource['name']}' is not enabled"
        fix_with = (
            f"Please enable with 'az connectedk8s update -n {cluster_resource['name']} "
            f"-g {parse_resource_id(cluster_resource['id']).resource_group_name}"
        )
        if not enabled_oidc:
            error += " as an oidc issuer"
            fix_with += " --enable-oidc-issuer"
        if not enabled_wlif:
            sep = "" if enabled_oidc else " or"
            error += f"{sep} for workload identity federation"
            fix_with += " --enable-workload-identity"
        error += ".\n"
        error += f"{fix_with}'."

        if any([not enabled_oidc, not enabled_wlif]):
            raise ValidationError(error)

        oidc_issuer_profile: dict = cluster_resource["properties"]["oidcIssuerProfile"]
        issuer_key = "selfHostedIssuerUrl" if use_self_hosted_issuer else "issuerUrl"
        issuer_url = oidc_issuer_profile.get(issuer_key)
        if not issuer_url:
            raise ValidationError(f"No {issuer_key} is available. Check cluster config.")
        return issuer_url

    def federate_msi(
        self,
        mi_resource_id_container: ResourceIdContainer,
        oidc_issuer: str,
        subject: str,
        federated_credential_name: str,
    ):
        if self._find_federated_cred(
            mi_resource_id_container=mi_resource_id_container, issuer_url=oidc_issuer, subject=subject
        ):
            logger.debug(
                f"This OIDC issuer '{oidc_issuer}'\n"
                f"and subject '{subject}' combo are already associated "
                f"with identity '{mi_resource_id_container.resource_name}'.\n"
                "No new federated credential will be created."
            )
            return
        # TODO - @digimaun
        self.msi_mgmt_client._config.subscription_id = mi_resource_id_container.subscription_id
        self.msi_mgmt_client.federated_identity_credentials.create_or_update(
            resource_group_name=mi_resource_id_container.resource_group_name,
            resource_name=mi_resource_id_container.resource_name,
            federated_identity_credential_resource_name=federated_credential_name,
            parameters={
                "properties": {
                    "subject": subject,
                    "audiences": ["api://AzureADTokenExchange"],
                    "issuer": oidc_issuer,
                }
            },
        )

    def _repair_federated_cred_issuer(
        self,
        mi_resource_id_container: ResourceIdContainer,
        issuer_url: str,
        subject: str,
    ):
        try:
            federated_cred = self._find_federated_cred(
                mi_resource_id_container=mi_resource_id_container,
                issuer_url=issuer_url,
                subject=subject,
                match_trailing_slash=True,
            )
        except HttpResponseError as http_exc:
            raise ValidationError(
                "Failed to inspect federated identity credentials for identity "
                f"'{mi_resource_id_container.resource_name}' while checking the SecretSync issuer.\n"
                f"Error: {http_exc}\n\n"
                "Ensure you have permission to read federated identity credentials. "
                "You can inspect them manually with:\n"
                f"az identity federated-credential list "
                f"--identity-name '{mi_resource_id_container.resource_name}' "
                f"--resource-group '{mi_resource_id_container.resource_group_name}' "
                f"--subscription '{mi_resource_id_container.subscription_id}'\n\n"
                "Please resolve the error, then rerun the command to apply the repair."
            )
        if not federated_cred:
            return

        cred_props: dict = federated_cred["properties"]
        if cred_props.get("issuer") == issuer_url:
            return

        self.msi_mgmt_client._config.subscription_id = mi_resource_id_container.subscription_id
        try:
            self.msi_mgmt_client.federated_identity_credentials.create_or_update(
                resource_group_name=mi_resource_id_container.resource_group_name,
                resource_name=mi_resource_id_container.resource_name,
                federated_identity_credential_resource_name=federated_cred["name"],
                parameters={
                    "properties": {
                        "subject": cred_props["subject"],
                        "audiences": cred_props["audiences"],
                        "issuer": issuer_url,
                    }
                },
            )
        except HttpResponseError as http_exc:
            raise ValidationError(
                f"Failed to repair federated identity credential '{federated_cred['name']}' "
                f"for identity '{mi_resource_id_container.resource_name}'.\n"
                f"Error: {http_exc}\n\n"
                "Update its issuer manually with:\n"
                f"az identity federated-credential update "
                f"--name '{federated_cred['name']}' "
                f"--identity-name '{mi_resource_id_container.resource_name}' "
                f"--resource-group '{mi_resource_id_container.resource_group_name}' "
                f"--issuer '{issuer_url}' "
                f"--subscription '{mi_resource_id_container.subscription_id}'"
            )

    def unfederate_msi(
        self,
        mi_resource_id_container: ResourceIdContainer,
        federated_credential_name: str,
    ):
        # TODO - @digimaun
        self.msi_mgmt_client._config.subscription_id = mi_resource_id_container.subscription_id
        self.msi_mgmt_client.federated_identity_credentials.delete(
            resource_group_name=mi_resource_id_container.resource_group_name,
            resource_name=mi_resource_id_container.resource_name,
            federated_identity_credential_resource_name=federated_credential_name,
        )

    def _find_federated_cred(
        self,
        mi_resource_id_container: ResourceIdContainer,
        issuer_url: str,
        subject: str,
        match_trailing_slash: bool = False,
    ) -> Optional[dict]:
        # TODO - @digimaun
        self.msi_mgmt_client._config.subscription_id = mi_resource_id_container.subscription_id
        cred_iteratable = self.msi_mgmt_client.federated_identity_credentials.list(
            resource_group_name=mi_resource_id_container.resource_group_name,
            resource_name=mi_resource_id_container.resource_name,
        )
        trailing_slash_match = None
        for cred in cred_iteratable:
            cred_props: dict = cred["properties"]
            if cred_props.get("subject") != subject:
                continue
            cred_issuer = cred_props.get("issuer")
            if cred_issuer == issuer_url:
                return cred
            if (
                match_trailing_slash
                and trailing_slash_match is None
                and isinstance(cred_issuer, str)
                and oidc_issuers_match(cred_issuer, issuer_url)
            ):
                trailing_slash_match = cred
        return trailing_slash_match


def ensure_feature_key_compat(features: Dict[str, str]):
    if not COMPAT_FEAT_KEY_SET:
        raise ValidationError("No feature keys are supported in this version of IoT Operations.")
    for feat in features:
        if feat not in COMPAT_FEAT_KEY_SET:
            raise InvalidArgumentValueError(f"Supported feature keys: {', '.join(COMPAT_FEAT_KEY_SET)}")


def parse_feature_kvp_nargs(features: Optional[List[str]] = None, strict: bool = False) -> Optional[Dict[str, dict]]:
    features: Dict[str, str] = parse_kvp_nargs(features)
    if not features:
        return features

    if strict:
        ensure_feature_key_compat(features)

    features_payload = {}
    errors = []
    mode_pattern = re.compile(r"^\w+\.mode$")
    setting_pattern = re.compile(r"^\w+\.settings\.[^.\s]+$")

    for key in features:
        if not (mode_pattern.match(key) or setting_pattern.match(key)):
            errors.append(
                f"{key} is invalid. Feature keys must be in the form "
                f"'{{component}}.mode' or '{{component}}.settings.{{setting}}'."
            )
            continue

        split_key = key.split(".")
        split_key_len = len(split_key)
        nested_key = "settings" if split_key_len >= 3 else "mode"
        if split_key[0] not in features_payload:
            features_payload[split_key[0]] = {}
        if nested_key == "settings":
            if "settings" not in features_payload[split_key[0]]:
                features_payload[split_key[0]][nested_key] = {}
            if features[key] not in ["Enabled", "Disabled"]:
                errors.append(f"{key} has an invalid value. Known setting values are: 'Enabled' or 'Disabled'.")
                continue
            features_payload[split_key[0]][nested_key][split_key[2]] = features[key]
        if nested_key == "mode":
            if key == "mcp.mode" and features[key] not in ["Preview", "Disabled"]:
                errors.append(f"{key} has an invalid value. Known mode values are: 'Preview' or 'Disabled'.")
                continue
            if features[key] not in ["Stable", "Preview", "Disabled"]:
                errors.append(f"{key} has an invalid value. Known mode values are: 'Stable', 'Preview' or 'Disabled'.")
                continue
            features_payload[split_key[0]][nested_key] = features[key]

    if errors:
        raise InvalidArgumentValueError("\n".join(errors))

    return features_payload
