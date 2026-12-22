.. :changelog:

===============
Release History
===============

unreleased
==========

* Deprecate the connector-specific namespace commands. They still work but now print a deprecation warning
  that points to the generalized replacement, and they will be removed in a future release:
  ``iot ops ns device endpoint inbound add <type>`` (use ``iot ops ns device endpoint inbound apply``),
  ``iot ops ns asset <type> create/update`` (use ``iot ops ns asset create/update``), and
  ``iot ops ns asset <type> dataset|datapoint|event-group|event|stream|mgmt-group|mgmt-action``
  (use the matching ``iot ops ns asset <subgroup>`` command).
* ``iot ops identity assign --usage schema``: Federate the ``aio-edge-registry`` service account on AIO 1.6 and later,
  including previews. AIO 1.5 and earlier still use ``adr-schema-registry``. Users who already ran the command
  on AIO 1.6 should run it again; the old ``adr-schema-registry`` credential is left in place, and the command
  prints how to delete it.
  ``iot ops clone`` now also copies ``aio-edge-registry`` federated credentials.
* ``iot ops live-data enable``: Add ``--adr-reader-object-ids`` and ``--eg-subscriber-object-ids``
  as the preferred parameter names. Retain ``--user-object-ids`` and ``--subscriber-object-ids``
  as compatibility aliases; permissions and behavior are unchanged.
* Prepare stable CLI ``2.12.0`` with AIO 2612 GA-channel, preview-channel, and Fairfax qualification inputs.
  Public GA and Fairfax use AIO ``1.5.87 stable`` from the shared 2612 instance template.
  Preview uses AIO ``1.6.0-preview.115`` on the final ``preview`` train.
  Fairfax retains ``1.5.46 stable`` as a supported upgrade source.
* Preview deployments use the public connector registry and updated MCP policy actions.
  The source Edge Registry resource remains disabled by default, and the MCP Reader policy includes ``broker_metadata``.
  Both Public runtime channels support ``--sku Standard`` and ``--sku Essentials``; leaving SKU unset preserves defaults.
* ``iot ops support create-bundle``: Collect observability resources labelled ``meso-gateway``
  and ``meso-node``, while retaining support for the older observability labels.
* Initial baseline.
* ``iot ops check``: Stop requiring the retired MQTT broker diagnostics Service and pods.
  Broker diagnostics configuration, diagnostics probe, and other runtime health checks are unchanged.
* ``iot ops support create-bundle``: Warn when requested internal broker traces are unavailable
  because the diagnostics pod is absent, as expected in AIO 2610 GA/preview and later.
  Other resources and pod logs are still collected. Legacy trace collection remains supported,
  and trace collection failures are now visible as warnings.
* Long-running Azure operations are first checked after 2, 3, 5 and 10 seconds, then every 15 seconds,
  so quick operations complete sooner. The number of checks is unchanged.
* ``iot ops mgmt-actions enable``: Assign Event Grid roles before creating the dataflow endpoint,
  request graph, and response dataflow to avoid starting dataflows before access is assigned.
  Role propagation can still delay connectivity.
