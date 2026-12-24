# Management Actions — Quickstart

A fast way to exercise the management actions scenario in Azure IoT Operations.

These scripts provision a complete end-to-end setup (device, endpoint, asset with
management group and action, Event Grid namespace, and management actions enablement)
so you can start invoking management actions in minutes.

## Prerequisites

- An **Azure IoT Operations instance** already deployed on an Arc-connected cluster
- **kubectl** configured to the target cluster (only if deploying the OPC PLC simulator)
- **az login** completed with access to the instance's subscription
- The `azure-iot-ops` CLI extension installed (`az extension add --upgrade -n azure-iot-ops`)

### UAMI Prerequisites

Using a user-assigned managed identity (`user_assigned_mi` / `$userAssignedMI`)
requires **workload identity federation** and the **OIDC issuer** to be enabled on
the Arc-connected cluster. Both can be enabled when connecting the cluster:

```bash
az connectedk8s connect \
    --name $cluster_name \
    --resource-group $rg_name \
    --location $location \
    --enable-oidc-issuer \
    --enable-workload-identity
```

A federated credential must also be configured on the UAMI trusting the cluster's
service account. If these prerequisites are not met, UAMI-based authentication for
the Event Grid dataflow endpoint will fail at runtime.

## Quick Start

### Bash

```bash
# 1. Create your personal config (gitignored)
cp .env.example.sh .env.sh

# 2. Edit .env.sh — at minimum set instance and resource_group
#    vi .env.sh

# 3. Run the quickstart
bash quickstart.sh
```

### PowerShell

```powershell
# 1. Create your personal config (gitignored)
Copy-Item .env.example.ps1 .env.ps1

# 2. Edit .env.ps1 — at minimum set $instance and $resourceGroup
#    notepad .env.ps1

# 3. Run the quickstart
./quickstart.ps1
```

## What the Script Does

1. Discovers **instance and ADR namespace metadata** (namespace ID, location, extended location)
2. **(Optional)** Creates an Event Grid namespace with topic spaces enabled
3. **(Optional)** Deploys the OPC PLC simulator pod on the cluster (OPC UA only)
4. Creates a **device** with an inbound endpoint (protocol-specific)
5. Creates an **asset** with a management group and action
6. **Enables management actions** on the IoT Operations instance, which provisions:
   - **Event Grid namespace**: topic space and topic templates
   - **Device Registry namespace**: managed identity and management endpoint entry
   - **IoT Operations instance**: EG dataflow endpoint, dataflow graph, and response dataflow
   - **Role assignments** (unless `--skip-ra`): ADR namespace roles and dataflow identity roles

On completion, the script prints next-step commands you can copy-paste:

```
az iot ops mgmt-actions show ...      # Verify everything is wired up
az iot ops mgmt-actions execute ...   # Invoke an action
az iot ops mgmt-actions disable ...   # Teardown
```

> **Tip:** Run `mgmt-actions show` and check that `enabled` is `true`
> before attempting `execute`. The dataflow graph and response dataflow may
> take a few seconds to reconcile after `enable` completes.

### Re-running the Script

The script is idempotent — re-running it produces the same result.

### Request topic filter

Request graphs follow one path: Event Grid source -> prefix map -> internal-topic filter -> local MQTT destination. The filter checks the local topic after the map removes `actions/requests/<instance>/`. It drops topics starting with `$` and the roots and subtrees `statestore`, `clients/statestore`, `adr`, `akri`, and `aio/registry`. Client service topics, near matches such as `adr-device`, and nested customer topics such as `customer/adr` remain allowed. The response dataflow is unchanged.

The configured registry endpoint must contain `azureiotoperations/graph-dataflow-map:1.0.0`, `azureiotoperations/graph-dataflow-filter:1.1.0`, and their referenced modules. This filter is not per-device authorization or a complete list of internal service topics.

To add the filter to an existing installation, re-run `mgmt-actions enable` with the original Event Grid namespace, managed identity, dataflow profile, and role options. Graphs matching the CLI's earlier three-node configuration are updated in place without tearing down the other management-action resources. The graph keeps its registry endpoint unless `--registry-endpoint` is passed, and retains its mode and other settings. A graph with the filter is skipped unless its registry is explicitly changed. The graph may need time to reconcile after an update.

Customized graphs are left unchanged with a warning, even if `--registry-endpoint` is passed. Verify their internal-topic filter manually. `mgmt-actions show` reports resource presence, not whether an existing graph has the filter.

### Event Grid access and existing installations

ADR and Dataflows use managed identities, which Event Grid authorizes through Azure RBAC, so `enable` creates no permission bindings. `--eg-client-group` is deprecated and ignored.

Installations enabled by an earlier CLI with the default client group, `$all`, can have legacy permission bindings for the instance. When `mgmt-actions show` finds them, it warns and prints the command that deletes just those bindings:

```bash
az resource delete --ids "<permission-binding-resource-id>" "<permission-binding-resource-id>"
```

Re-running `enable` with an upgraded CLI also removes them, but pass the same options used originally, because omitted options fall back to their defaults. Without the original `--mi-user-assigned`, the dataflow endpoint switches to the extension identity. Unless `--skip-ra` is passed, that identity gets the roles, and omitting the original `--adr-role-ids` or `--ops-role-ids` assigns any missing default roles. Without the original `--dataflow-profile`, enable looks in the default profile and tries to create the request graph and response dataflow there.

Clients authorized only by those bindings lose access to the management action topics. The Activity Log records each deletion. To restore access for those clients, create a permission binding for a client group that contains them.

Re-running enable keeps permission bindings for other client groups and all role assignments, and warns with a delete command for those bindings. If a legacy binding can't be removed, for example because of a resource lock, enable warns with its delete command and continues. `disable` removes both management-action bindings whatever their client group.

## Switching Protocols

The default configuration uses **OPC UA** with the OPC PLC simulator. To switch to
a different protocol (e.g., ONVIF):

1. In the config section, **comment out** the `Protocol: OPC UA` block
2. **Uncomment** the `Protocol: ONVIF` block (or create a new one)
3. Edit the **management groups JSON** in the `Asset + management group + action`
   section of the script to match your protocol's action shape

The device and asset creation are protocol-agnostic.
Only the inbound endpoint command and management groups payload differ by protocol.

## Configuration Reference

### Required

| Variable (bash) | Variable (PS) | Description |
|---|---|---|
| `instance` | `$instance` | IoT Operations instance name |
| `resource_group` | `$resourceGroup` | Resource group containing the instance |

### Event Grid

| Variable (bash) | Variable (PS) | Default | Description |
|---|---|---|---|
| `eg_resource_id` | `$egResourceId` | *(empty)* | Full ARM resource ID of an existing EG namespace. If empty, auto-creates `${instance}-egns` in the instance's resource group and location. |

### Protocol Config

| Variable (bash) | Variable (PS) | Default | Description |
|---|---|---|---|
| `protocol` | `$protocol` | `opcua` | Endpoint protocol type (`opcua`, `onvif`) |
| `endpoint_name` | `$endpointName` | `anonymous-endpoint` | Inbound endpoint name on the device |
| `endpoint_address` | `$endpointAddress` | `opc.tcp://opcplc-000000.azure-iot-operations:50000` | Protocol-specific endpoint address |
| `deploy_opc_plc` | `$deployOpcPlc` | `true` | Deploy the OPC PLC simulator pod (OPC UA only) |
| `asset_name` | `$assetName` | `method-call-asset` | Asset resource name |
| `mgmt_group_name` | `$mgmtGroupName` | `managementGroup` | Management group name |
| `action_name` | `$actionName` | `Switch` | Action name (used in next-steps hints) |

### Identity & Security

| Variable (bash) | Variable (PS) | Default | Description |
|---|---|---|---|
| `user_assigned_mi` | `$userAssignedMI` | *(empty)* | Full UAMI resource ID. If empty, uses system MI. See [UAMI prerequisites](#uami-prerequisites). |
| `skip_role_assignments` | `$skipRoleAssignments` | `false` | Skip role assignment creation during enable |

### Other

| Variable (bash) | Variable (PS) | Default | Description |
|---|---|---|---|
| `device_name` | `$deviceName` | `test-device` | Device resource name |
| `add_insecure_listener` | `$addInsecureListener` | `false` | Add a no-auth MQTT listener on port 1883 (see [Debugging with MQTT](#debugging-with-mqtt)) |
| `registry_host` | `$registryHost` | *(empty)* | Non-default container registry hostname |
| `adr_api_version` | `$adrApiVersion` | `2026-04-01` | ADR API version for asset creation |

## Debugging with MQTT

If you set `add_insecure_listener` / `$addInsecureListener` to `true`, the script
creates a no-auth broker listener on port 1883. To access it from your local
machine, port-forward the broker pod:

```bash
kubectl port-forward aio-broker-frontend-0 1883:1883 -n azure-iot-operations
```

You can then subscribe to all broker traffic with a local MQTT client:

```bash
mosquitto_sub -h localhost -p 1883 -t '#' -v
```
