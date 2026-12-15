# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

import pytest
from azure.core.exceptions import HttpResponseError

from ..generators import generate_random_string

AZ_CLIENT_PATH = "azext_edge.edge.util.az_client"

ARM_FACTORIES = [
    "get_extloc_mgmt_client", "get_ssc_mgmt_client", "get_msi_mgmt_client",
    "get_clusterconfig_mgmt_client", "get_connectedk8s_mgmt_client", "get_storage_mgmt_client",
    "get_eventgrid_mgmt_client", "get_registry_mgmt_client", "get_iotops_mgmt_client",
    "get_health_mgmt_client", "get_resource_client", "get_authz_client",
]


@pytest.mark.parametrize("factory_name", ARM_FACTORIES)
@pytest.mark.parametrize("endpoint", [
    "https://management.azure.com/", "https://management.usgovcloudapi.net/",
    "https://management.usgovcloudapi.net", "https://management.chinacloudapi.cn",
])
def test_arm_factory_defaults_scope_from_endpoint(mocker, factory_name, endpoint):
    from azext_edge.edge.util import az_client

    active_cloud_patch = mocker.patch("azure.cli.core.cloud.get_active_cloud")
    client = getattr(az_client, factory_name)(subscription_id="subscription", endpoint=endpoint)

    assert client._config.credential_scopes == [f"{endpoint.rstrip('/')}/.default"]
    assert client._config.authentication_policy._scopes == (f"{endpoint.rstrip('/')}/.default",)
    assert client._client._base_url == endpoint
    active_cloud_patch.assert_not_called()


@pytest.mark.parametrize("factory_name", ARM_FACTORIES)
@pytest.mark.parametrize("omitted", [{}, {"endpoint": None}])
@pytest.mark.parametrize("resource_manager", [
    "https://management.azure.com", "https://management.usgovcloudapi.net/",
])
def test_arm_factory_defaults_to_active_cloud(mocker, factory_name, omitted, resource_manager):
    from types import SimpleNamespace

    from azext_edge.edge.util import az_client

    mocker.patch(
        "azure.cli.core.cloud.get_active_cloud",
        return_value=SimpleNamespace(endpoints=SimpleNamespace(resource_manager=resource_manager)),
    )
    client = getattr(az_client, factory_name)(subscription_id="subscription", **omitted)

    assert client._client._base_url == resource_manager
    assert client._config.credential_scopes == [f"{resource_manager.rstrip('/')}/.default"]


@pytest.mark.parametrize("factory_name", ARM_FACTORIES)
def test_arm_factory_preserves_explicit_scopes(factory_name):
    from azext_edge.edge.util import az_client

    scopes = ["https://management.core.usgovcloudapi.net/.default"]
    client = getattr(az_client, factory_name)(
        subscription_id="subscription",
        endpoint="https://management.usgovcloudapi.net/",
        credential_scopes=scopes,
    )

    assert client._config.credential_scopes == scopes
    assert client._config.authentication_policy._scopes == tuple(scopes)


@pytest.mark.parametrize("scope", [None, "https://vault.usgovcloudapi.net/.default"])
def test_keyvault_factory_keeps_data_plane_scope(scope):
    from azext_edge.edge.util.az_client import get_keyvault_client

    client = get_keyvault_client(
        subscription_id="subscription",
        endpoint="https://management.usgovcloudapi.net/",
        keyvault_scope=scope,
    )
    assert client._config.credential_scopes == [scope or "https://vault.azure.net/.default"]


@pytest.mark.parametrize("api_version,expected", [
    (None, "2026-10-01"),
    ("2026-07-01", "2026-07-01"),
    ("2026-10-01", "2026-10-01"),
    ("2026-11-01-preview", "2026-11-01-preview"),
    ("2026-12-01-preview", "2026-12-01-preview"),
])
def test_iotops_management_api_default_and_overrides(api_version, expected):
    from azext_edge.edge.util.az_client import DEFAULT_IOTOPS_MGMT_API_VERSION, get_iotops_mgmt_client

    kwargs = {"api_version": api_version} if api_version else {}
    client = get_iotops_mgmt_client(subscription_id="00000000-0000-0000-0000-000000000000", **kwargs)

    assert DEFAULT_IOTOPS_MGMT_API_VERSION.value == "2026-10-01"
    assert client._config.api_version == expected


@pytest.mark.parametrize("done", [True, False])
def test_wait_for_terminal_state(mocker, done):
    # could be fixture with param
    sleep_patch = mocker.patch(f"{AZ_CLIENT_PATH}.sleep")
    poll_num = 10
    mocker.patch(f"{AZ_CLIENT_PATH}.POLL_RETRIES", poll_num)

    poller = mocker.Mock()
    poller.done.return_value = done
    poller.result.return_value = generate_random_string()

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    if done:
        result = wait_for_terminal_state(poller)
        assert result == poller.result.return_value
        poller.result.assert_called_once_with()
    else:
        from azext_edge.edge.util.az_client import OperationTimeoutError

        with pytest.raises(OperationTimeoutError, match="110 seconds"):
            wait_for_terminal_state(poller)
        poller.result.assert_not_called()
    assert sleep_patch.call_count == (0 if done else poll_num)


def test_wait_for_terminal_state_default_timeout(mocker):
    from azext_edge.edge.util.az_client import OperationTimeoutError, wait_for_terminal_state

    sleep_patch = mocker.patch(f"{AZ_CLIENT_PATH}.sleep")
    poller = mocker.Mock()
    poller.done.return_value = False

    with pytest.raises(OperationTimeoutError, match="3560 seconds") as exc:
        wait_for_terminal_state(poller)

    assert sleep_patch.call_args_list == [mocker.call(delay) for delay in (2, 3, 5, 10)] + [mocker.call(15)] * 236
    assert "does not cancel" in str(exc.value)
    poller.result.assert_not_called()


@pytest.mark.parametrize("completion_check", [2, 241])
def test_wait_for_terminal_state_completes_during_polling(mocker, completion_check):
    from azext_edge.edge.util.az_client import wait_for_terminal_state

    sleep_patch = mocker.patch(f"{AZ_CLIENT_PATH}.sleep")
    poller = mocker.Mock()
    poller.done.side_effect = [False] * (completion_check - 1) + [True, True]

    assert wait_for_terminal_state(poller) == poller.result.return_value
    assert sleep_patch.call_count == completion_check - 1
    poller.result.assert_called_once_with()


@pytest.mark.parametrize("retries, wait_sec, expected", [
    (240, 15, [2, 3, 5, 10] + [15] * 236),
    (2, 15, [2, 3]),
    (6, 4, [2, 3, 4, 4, 4, 4]),
    (3, 0, [0, 0, 0]),
])
def test_wait_for_terminal_states_backs_off(mocker, retries, wait_sec, expected):
    from azext_edge.edge.util.az_client import wait_for_terminal_states

    sleep_patch = mocker.patch(f"{AZ_CLIENT_PATH}.sleep")
    poller = mocker.Mock()
    poller.done.return_value = False

    assert wait_for_terminal_states(poller, retries=retries, wait_sec=wait_sec) == (poller,)
    assert sleep_patch.call_args_list == [mocker.call(delay) for delay in expected]


def _get_http_response_error(mocker, payload, status_code=200, text=""):
    response = mocker.Mock()
    response.status_code = status_code
    response.reason = "OK"
    response.headers = {}
    response.json.return_value = payload
    response.text.return_value = text
    return HttpResponseError(response=response)


def test_wait_for_terminal_state_formats_failed_lro(mocker):
    error = _get_http_response_error(
        mocker,
        {
            "status": "Failed",
            "error": {
                "code": "ResourceOperationFailure",
                "message": "The resource operation failed.",
                "details": [
                    {"code": "ReconcileFailed", "message": "A child resource could not be removed."},
                    "Retry the operation.",
                ],
            },
        },
    )
    error.response.headers = {"x-ms-request-id": "request-id"}
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError) as exc_info:
        wait_for_terminal_state(poller)

    assert exc_info.value is error
    assert error.message == (
        "Long-running operation failed with status 'Failed'.\n"
        "Code: ResourceOperationFailure\n"
        "Message: The resource operation failed.\n"
        "Details:\n"
        "  - ReconcileFailed: A child resource could not be removed.\n"
        "  - Retry the operation.\n"
        "Request ID: request-id"
    )
    assert str(error) == error.message


@pytest.mark.parametrize("service_error", [None, {}])
def test_wait_for_terminal_state_formats_canceled_lro_without_error(mocker, service_error):
    error = _get_http_response_error(mocker, {"status": "Canceled", "error": service_error})
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError):
        wait_for_terminal_state(poller)

    assert error.message == (
        "Long-running operation failed with status 'Canceled'.\n"
        "The service returned no error details."
    )


def test_wait_for_terminal_state_formats_nonstandard_lro_error(mocker):
    error = _get_http_response_error(mocker, {"status": "Failed", "error": "Reconciliation failed."})
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError):
        wait_for_terminal_state(poller)

    assert error.message == (
        "Long-running operation failed with status 'Failed'.\n"
        "Error: Reconciliation failed."
    )


@pytest.mark.parametrize(
    "payload,status_code",
    [
        ({"status": "Succeeded"}, 200),
        ({"status": "Failed"}, 500),
        (["Failed"], 200),
    ],
)
def test_wait_for_terminal_state_preserves_nonmatching_error(mocker, payload, status_code):
    error = _get_http_response_error(mocker, payload, status_code=status_code)
    original_message = error.message
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError):
        wait_for_terminal_state(poller)

    assert error.message == original_message


def test_wait_for_terminal_state_preserves_standard_arm_error(mocker):
    error = _get_http_response_error(
        mocker,
        {"status": "Failed"},
        text='{"error":{"code":"Conflict","message":"A dependency exists."}}',
    )
    original_message = error.message
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError):
        wait_for_terminal_state(poller)

    assert error.message == original_message


def test_wait_for_terminal_state_preserves_unreadable_response(mocker):
    error = _get_http_response_error(mocker, {"status": "Failed"})
    error.response.json.side_effect = ValueError("Invalid JSON")
    original_message = error.message
    poller = mocker.Mock()
    poller.done.return_value = True
    poller.result.side_effect = error

    from azext_edge.edge.util.az_client import wait_for_terminal_state

    with pytest.raises(HttpResponseError):
        wait_for_terminal_state(poller)

    assert error.message == original_message


def test_get_tenant_id(mocker):
    tenant_id = generate_random_string()
    profile_patch = mocker.patch("azure.cli.core._profile.Profile", autospec=True)
    profile_patch.return_value.get_subscription.return_value = {"tenantId": tenant_id}

    from azext_edge.edge.util.az_client import get_tenant_id

    result = get_tenant_id()
    assert result == tenant_id
    profile_patch.assert_called_once()
