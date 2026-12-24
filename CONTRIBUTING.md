# Contributing

This guide will assist you in setting up a local development environment for this extension.

We also regularly utilize GitHub Codespaces, and have automated this environment setup in our [devcontainer config](./.devcontainer/devcontainer.json)

## Cloud-aware management clients

Pass the active cloud's ARM endpoint and identity-resource scope when constructing
management clients through the factories in `edge/util/az_client.py`.
Resolve the scope from `endpoints.active_directory_resource_id` using Azure CLI's
`resource_to_scopes`, preserving the resource's trailing slash. Never derive the
audience from `endpoints.resource_manager`: custom routing endpoints such as
Canary need not be registered Entra resources.
For endpoint-only callers, factories resolve omitted scopes from the active CLI
cloud's identity resource. Explicit scopes are preserved. Without an endpoint
override, generated clients retain their public-Azure defaults.

Providers derived from `Queryable` should use `_get_client_kwargs()`, including
for `PermissionManager` and `register_providers`. Other callers can pass
`CloudConfig(cmd).arm_client_kwargs` alongside the target subscription ID.
Preserve subscription IDs from resource references for cross-subscription operations.
These settings are for ARM clients only; Key Vault and other data-plane clients
must retain their service-specific scopes.

For Event Grid MQTT in Azure Government, the broker hostname uses
`*.eventgrid.azure.us`, but the token audience remains `https://eventgrid.azure.net`
(`https://eventgrid.azure.net/.default` for user-assigned managed identity scopes).
Resolve this through `CloudConfig.eventgrid_audience`; do not derive the audience
from the broker hostname. This does not change the Government authentication authority.
Existing endpoints with a `.us` audience need their authentication settings updated;
installing the fixed CLI alone does not repair deployed endpoints.

The request-level tests in
[`test_arm_cloud_unit.py`](./azext_edge/tests/edge/orchestration/test_arm_cloud_unit.py)
verify request hosts and requested credential scopes with mocked transport.
China endpoint coverage verifies configuration only, not live AIO service availability.
The permission-preflight helper coverage exercises the helper directly; it is not
currently called by the deployment workflow.

### Live ARM authentication regression tests

[`test_arm_cloud_int.py`](./azext_edge/tests/edge/orchestration/test_arm_cloud_int.py)
uses the source checkout's providers and real Azure CLI credentials, not mocked
tokens or whichever extension wheel happens to be installed. It performs only
reads and never changes the selected cloud, subscription, endpoint, or resources.
Run it separately with a login/subscription for each target cloud
(`AzureCloud` and `AzureUSGovernment`); cases for the other cloud
are explicitly skipped, not considered validated. Prefer separate
`AZURE_CONFIG_DIR` directories for each cloud on shared machines.

The suite checks endpoint-only factory authentication, schema-registry show
(and list/discovery when no registry ID is supplied), and public-cloud preview
instance API authentication. Set `azext_edge_arm_endpoint` to additionally run the
same checks through a custom endpoint without changing the saved cloud:

```bash
pytest azext_edge/tests/edge/orchestration/test_arm_cloud_int.py

azext_edge_arm_endpoint=https://eastus2euap.management.azure.com \
  pytest azext_edge/tests/edge/orchestration/test_arm_cloud_int.py
```

For cluster qualification, run once per existing GA/public, GA/Fairfax, and
preview/public cluster, explicitly setting the expected runtime channel:

```bash
azext_edge_rg=<resource-group> azext_edge_instance=<instance> \
azext_edge_runtime_channel=stable \
  pytest azext_edge/tests/edge/orchestration/test_arm_cloud_int.py
```

Use `azext_edge_runtime_channel=preview` for the preview cluster. These checks
read the actual instance using the selected runtime profile's API, discover its
custom location, connected cluster and extensions, require the expected channel
and a ready runtime, then read the associated schema registry and resource-group
permissions. Cross-subscription registry references retain their subscription.
Optionally set `azext_edge_schema_registry_id` to target the standalone
schema-registry check at a particular existing registry.

The shared runtime-qualification prerequisite also invokes the installed CLI;
install the candidate wheel in an isolated `AZURE_EXTENSION_DIR` for cluster
qualification so that both the prerequisite and source-provider checks use the fix.

Authentication, authorization, missing configured resources, and API errors fail
the tests; they are not converted to skips. Preview API cases skip Fairfax,
where the preview runtime is not supported. China is outside this live matrix. These reads do not
prove create/update/delete or successful role-assignment writes.
For write-path qualification, install the candidate wheel in an isolated
`AZURE_EXTENSION_DIR` and run the existing
[`test_schema_registry_int.py`](./azext_edge/tests/edge/orchestration/resources/test_schema_registry_int.py)
suite in a disposable resource group. That suite creates storage and registries,
verifies storage RBAC, and deletes its test resources; do not run it against
production resources.

## OCI registry authentication

Treat OCI references returned by ARM as untrusted, including connector metadata,
configuration schemas, and registry endpoint hosts. Keep authority validation in
`edge/util/oci_client.py` before credential acquisition or URL construction, not only
in command argument validators. Registries must use DNS hostnames with an optional
valid port; ACR authentication requires a hostname without a port in the active cloud.

Token exchanges and manifest requests must not follow redirects. Blob downloads
may follow validated HTTPS redirects, dropping bearer credentials when the origin
changes, including a port change. Never restore credentials later in a redirect chain.
ACR exchange uses `https://containerregistry.azure.net/.default`, matching Azure CLI's
ACR audience across clouds; never fall back to an ARM-scoped token. Clouds without
an ACR suffix can still pull public artifacts anonymously, but must not receive
Azure credentials through a fallback to the public-cloud ACR suffix. If authentication
requires fresh consent, sign in with
`az login --scope https://containerregistry.azure.net/.default`.
See [ACR authentication scopes](https://learn.microsoft.com/azure/container-registry/container-registry-disable-authentication-as-arm).
Offline transport regressions are in
[`test_oci_client_unit.py`](./azext_edge/tests/utility/test_oci_client_unit.py).
Live exchange and private-artifact coverage is in
`test_validator_int.py::TestConnectorMetadataValidatorACR`. Configure
`azext_edge_acr_name` and `azext_edge_acr_artifact`, sign in to the target cloud,
and run `pytest azext_edge/tests/edge/adr/test_validator_int.py::TestConnectorMetadataValidatorACR`.
The exchange and private-fetch tests fail, rather than skip, on authentication
errors once configured, and verify that only ACR-scoped credentials are requested.

## Instance and child-resource APIs

Management-actions enablement uses `Instances.use_child_api()` before any external
write. Selection intersects the custom
location's enabled APIs for every required resource type with CLI-supported stable
APIs. Do not infer support from the runtime version or union unrelated types' APIs.
Validate the instance's custom-location ID before optional discovery or cache reuse.
Missing or invalid `extendedLocation.name` must fail before any external write;
invalid required instance state is not an optional-discovery failure.

Discovery uses `Microsoft.ExtendedLocation/customLocations/enabledResourceTypes/read`
when available, preserving the referenced subscription and active cloud endpoint.
Denied, unavailable, malformed, or empty discovery must not add a required permission
or block a previously authorized enablement. Never cache partial discovery results.
Validate collection, entry, and provider-namespace shapes before accepting discovery;
mixed valid/malformed metadata must discard the entire result, not imply missing support.
Validate each page envelope before SDK iterator flattening, including continuation-link
types and cycles. Cache capabilities only after all pages finish successfully.

The shared `Instances` client and the enablement client use the SDK retry-policy
seam to negotiate older supported stable APIs only for initial JSON instance or
child PUTs rejected with HTTP 400/404
`MissingAzureKubernetesMapping`. Do not parse error-message text, downgrade on unrelated
errors, replay accepted operations, or alter read/delete or deployment/upgrade clients.
Bound negotiation by the existing supported API enum, not a runtime-version table.
Keep negotiation inside one SDK retry lifecycle: preserve caller retry limits,
already-consumed retry budgets, and the remaining timeout across API transitions.
Without readable capabilities, pre-write compatibility verification is not guaranteed.

Show and disable preserve the baseline resource-provider reads/deletes without
capability discovery or additional permissions. Do not impose enablement's child-write
preflight on these paths or add speculative API-downgrade retries.

Other providers using `Instances` inherit rejected-PUT negotiation without adding
capability-discovery reads or permissions. This includes identity assignment,
instance updates, registry endpoints, connector templates and dataflow resources.
Management-actions enable retains its optional pre-write capability discovery.
Explicit `use_runtime_profile()` clients for deployment and upgrade disable
negotiation, even when the profile API matches the default. Preview and unknown
APIs are not negotiated to stable APIs. Adding an API to
`IoTOpsMgmtApiVersion` requires verifying generated operations and payload compatibility.
Description updates distinguish omitted (`None`, preserve) from explicitly empty
(`""`, clear), including restoration after runtime-channel integration checks.

The request-level regressions in
[`test_instance_api_unit.py`](./azext_edge/tests/edge/orchestration/test_instance_api_unit.py)
exercise real discovery and management-actions orchestration with mocked transport.
The existing management-actions payload tests mock discovery only; they do not prove
API compatibility. Live backward-compatibility testing must pair the candidate CLI
with an older, unupgraded AIO instance, not only a freshly deployed current runtime.


> You can run all commands in this setup in `bash` or `cmd` environments, this documentation just shows the `powershell` flavor.

## Dev Setup

1. Get Python 3: https://www.python.org/downloads/

## Install and initialize a virtual environment

1. Create a virtual environment (example, named 'env3')

    ```powershell
    python -m venv env3
    ```


2. Activate your virtual environment

    Windows:

    ```powershell
    ./env3/Scripts/activate
    ```
    
    Unix: 
    
    ```bash
    source ./env3/bin/activate
    ```

> IMPORTANT: Ensure you keep this Python virtual environment. It is required for development.

## Local repository clones

### [azure-iot-ops-cli-extension](https://github.com/Azure/azure-iot-ops-cli-extension)

```powershell
git clone https://github.com/Azure/azure-iot-ops-cli-extension
```

### [azure-cli](https://github.com/Azure/azure-cli)

```powershell
git clone https://github.com/Azure/azure-cli
```

To assist in local development, it's suggested to utilize a local clone of the core [azure-cli](https://github.com/Azure/azure-cli) repository.

You may also utilize `azdev setup` (explained in [this later section](#install-and-configure-azure-cli-dev-tools)) to customize your local CLI installation, some options will download a version of CLI core on your behalf.

> IMPORTANT: When cloning the repositories and environments, ensure they are all siblings to each other. This makes things much easier down the line.

Example folder structure:
```text
source/
|-- .env3/
|-- azure-cli/
|-- azure-iot-ops-cli-extension/
|-- extensions/
```

The `extensions/` folder is optional, but allows you to isolate your installed extensions with an environment variable named `AZURE_EXTENSION_DIR` that points to it:

```powershell
$env:AZURE_EXTENSION_DIR="path/to/source/extensions"
```

Otherwise, you can utilize the default extension path `~/.azure/cliextensions`, but note that **this may cause conflicts** if your machine has an existing installation of `az` CLI and/or other CLI extensions.

## Install and configure [Azure CLI dev tools](https://github.com/Azure/azure-cli-dev-tools)

With your **virtual environment activated**:

1.  ```powershell
    (env) pip install azdev
    ```

2.  ```powershell
    (env) azdev setup -c ./path_to/azure-cli
    ```

    `azdev setup` can utilize your local copy of the `azure-cli` repository, or it can download one for you:
    - `azdev setup -c ./path_to/azure-cli` will use your local copy of the `azure-cli` repo
    - `azdev setup -c EDGE` will install the current dev branch of the `azure-cli` repo
    - `azdev setup` with no arguments provides an interactive setup experience
    - `azdev setup -h` will display other configuration options.

3. Verify your CLI is configured correctly:

    ```powershell
    (env) az -v
    ```

    You should see `Python location` with a Python executable in your local `env3` path:

    ```powershell
    Python location 'C:\src\azure-iot-ops-cli-extension\env3\Scripts\python.exe'
    ```

    You should see `Extensions directory` with the value you set for `AZURE_EXTENSION_DIR`, or `~/.azure/cliextensions`:

    ```powershell
    Extensions directory 'path/to/source/extensions'
    ```

## Install dev extension

Inside your `azure-iot-ops-cli-extension` directory, run

```powershell
(env) pip install -U --target $env:AZURE_EXTENSION_DIR/azure-iot-ops
```

> Note, if you did not setup the `AZURE_EXTENSION_DIR` variable in the previous step, this value is `~/.azure/cliextensions`

### Verify environment is setup correctly

Run a command that is present in the iot extension space

```powershell
az iot ops -h
```

If this works, then you should now be able to make changes to the extension and have them reflected immediately in your `az` CLI.

## Unit and integration Testing


Our tests are located inside `azext_edge/tests/`:
- `azext_edge/tests/edge` - core functionality tests
- `azext_edge/tests/utility` - utility unit tests

Inside `azext_edge/tests/edge` - the tests are broken up by category:

- `checks` - Check tests
- `init` - Init tests
- `mq` - Tests for MQTTBroker
- `orchestration` - Init/Create/Clone orchestration tests
- `rpsaas` - Cloud resource provider tests
- `support` - Support bundle tests

### Deployment polling timeouts

The CLI stops waiting after 60 minutes of polling per long-running operation
(240 intervals of 15 seconds by default). This client timeout does not cancel the
operation in Azure. For init/create ARM deployments, the timeout error includes
pending resource IDs and provisioning states, plus commands to inspect deployment
status and operations. Diagnostics follow pagination with bounded requests and a
30-second collection budget, checked after each page. A request in progress may
extend that budget. Lookup failures and incomplete diagnostics are reported
explicitly. Inspect the server-side state before retrying; deleting a pending
resource is not a supported general recovery procedure.

Malformed diagnostic responses do not replace the original timeout or discard
resource details already collected. Inspection commands quote Azure resource
names for Bash, PowerShell, and Windows cmd. Deletion retains its custom-location
soft-failure policy on timeout so extension cleanup is still attempted; other
deletion and upgrade timeouts stop the workflow and log the correlation ID.

### Tox

We support running tests locally using [Tox](https://tox.wiki/) - our [Tox testing guide](./docs/tox-testing.md) has more detailed information on our configuration.


Tox can be installed as part of our [`dev requirements`](./dev_requirements.txt), which are required to run tests locally:

```powershell
pip install -r path/to/source/dev_requirements.txt
```

To see available tox environments:

```powershell
tox -av
```

To run linters and unit test checks inside their own virtual environments, simply run:

```powershell
tox 
```

### Unit Tests


Unit tests end in `_unit.py` so execute the following command to run all unit tests:
```powershell
pytest -k "_unit.py"
```

Execute the following command to run the support bundle unit tests:

```powershell
pytest azext_edge/tests/edge/support -k "_unit.py"
```

### Integration Tests

> Integration tests are run against Azure resources and depend on various configured environment variables. Some tests also require a connection to a connected cluster with Azure IoT Operations deployed.

You can create a local `pytest.ini` using our [example file](./pytest.ini.example) by running:

```powershell
cp ./pytest.ini.example ./pytest.ini
```

Integration tests end in `_int.py` so execute the following command to run all integration tests,
```powershell
pytest -k "_int.py"
```

Example int tests runs:

_Init:_
```powershell
pytest azext_edge/tests/edge/init/int/test_init_int.py
```

_All support bundle int tests:_
```powershell
pytest azext_edge/tests/edge/support/create_bundle_int -k "_int.py"
```

You can also target specific test functions in any test file, such as:

```powershell
pytest azext_edge/tests/edge/checks/int/test_dataflow_int.py::test_dataflow_check
```

## Pull requests

Pull request titles **must** follow the [conventional commits specification](https://www.conventionalcommits.org/en/v1.0.0/#specification) before merging. This ensures that our production-ready branches can be easily parsed and processed by downstream tooling and aids us in creating effective release notes.

Pull requests should be opened in `DRAFT` mode unless they are considered ready for review to prevent churn on code that is still changing.

To simulate most of the CI checks running against your code, you can run [`tox`](#tox) locally to check the linters and unit tests in an isolated environment.

## Suggested tools and IDE configuration

### VSCode setup

1. Install VSCode

2. Install the required extensions
    * [`ms-python.python`](https://marketplace.visualstudio.com/items?itemName=ms-python.python) is recommended
    * [`python black`](https://marketplace.visualstudio.com/items?itemName=ms-python.black-formatter) for linting and auto-formatting


3. Set up `settings.json`

    ```json
    {
        "python.pythonPath": "path/to/source/env3/Scripts/python.exe",
        "python.venvPath": "path/to/source/",
        "python.linting.pylintEnabled": true,
        "python.autoComplete.extraPaths": [
            "path/to/source/env3/Lib/site-packages"
        ],
        "python.linting.flake8Enabled": true,
        "python.linting.flake8Args": [
            "--config=setup.cfg"
        ],
    }
    ```

4. Set up `launch.json`
    ```json
    {
        "version": "0.2.0",
        "configurations": [
            {
                "name": "Azure CLI Debug (Integrated Console)",
                "type": "python",
                "request": "launch",
                "pythonPath": "${config:python.pythonPath}",
                "program": "${workspaceRoot}/../azure-cli/src/azure-cli/azure/cli/__main__.py",
                "cwd": "${workspaceRoot}",
                "args": [
                    "--help"
                ],
                "console": "integratedTerminal",
                "debugOptions": [
                    "WaitOnAbnormalExit",
                    "WaitOnNormalExit",
                    "RedirectOutput"
                ],
                "justMyCode": false
            }
        ]
    }
    ```

    * launch.json was derived from [this](https://raw.githubusercontent.com/Azure/azure-cli/dev/.vscode/launch.json) file

    * Note: your "program" path might be different if you did not set up the folder structure as siblings as recommended above

    * Note: when passing args, ensure they are all comma separated.

    Correct:

    ```json
    "args": [
        "--a", "value", "--b", "value"
    ],
    ```

    Incorrect:

    ```json
    "args": [
        "--a value --b value"
    ],
    ```
5. You should now be able to place breakpoints in VSCode and see execution halt as the code hits them.

### Python command-line debugging

https://docs.python.org/3/library/pdb.html

1. `pip install pdbpp`
2. If you need a breakpoint, put `import pdb; pdb.set_trace()` in your code
3. Run your command, it should break execution wherever you put the breakpoint.

## Microsoft CLA

This project welcomes contributions and suggestions.  Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit https://cla.microsoft.com.

When you submit a pull request, a CLA-bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., label, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.
