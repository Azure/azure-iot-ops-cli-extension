# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

import pytest
from kubernetes.client.models import V1Node, V1NodeList, V1NodeStatus, V1ObjectMeta
from kubernetes.utils import parse_quantity

from azext_edge.edge.providers.check.common import (
    ACSA_MIN_NODE_KERNEL_VERSION,
    AIO_SUPPORTED_ARCHITECTURES,
    DISPLAY_BYTES_PER_GIGABYTE,
    MIN_NODE_MEMORY,
    MIN_NODE_STORAGE,
    MIN_NODE_VCPU,
    NODE_CONTROL_PLANE_LABEL,
)

from .....edge.util.machinery import scoped_semver_import
from ....generators import generate_random_string


@pytest.fixture
def mocked_node_client(mocked_client, mocker, request):
    params = getattr(request, "param", [])

    nodes = []
    for node_params in params:
        arch = node_params.pop("architecture", generate_random_string(size=5))
        operating_system = node_params.pop("operating_system", "")
        # Too annoying to make a valid one
        node_info = mocker.Mock(
            architecture=arch,
            kernel_version=node_params.pop("kernel_version", "0.0.0"),
            operating_system=operating_system,
        )
        control_plane = node_params.pop("control_plane", False)
        labels = {NODE_CONTROL_PLANE_LABEL: ""} if control_plane else None
        node = V1Node(
            metadata=V1ObjectMeta(name=generate_random_string(), labels=labels),
            status=V1NodeStatus(allocatable=node_params, node_info=node_info),
        )
        nodes.append(node)

    # patched_client = mocker.patch("azext_edge.edge.providers.base.client")
    mocked_client.CoreV1Api().list_node.return_value = V1NodeList(items=nodes)
    yield mocked_client


@pytest.mark.parametrize(
    "mocked_node_client",
    [
        [],
        [{"architecture": "amd64", "cpu": 4, "memory": "16G", "ephemeral-storage": "30G", "kernel_version": "5.4.0"}],
        [{"architecture": "arm64", "cpu": 6, "memory": "20G", "ephemeral-storage": "4G", "kernel_version": "6.0"}],
        [
            {
                "architecture": "amd64",
                "cpu": 5,
                "memory": "10G",
                "ephemeral-storage": "30G",
                "kernel_version": "5.15.0-000-alpha",
            },
        ],
        [
            {
                "architecture": "amd64",
                "cpu": 3,
                "memory": "20G",
                "ephemeral-storage": "30G",
                "kernel_version": "5.14.9-test-2",
            }
        ],
        [{"architecture": "x86", "cpu": 3, "memory": "20G", "ephemeral-storage": "30G"}],
        [
            {"architecture": "amd64", "cpu": 5, "memory": "10G", "ephemeral-storage": "30G"},
            {
                "architecture": "arm64",
            },
        ],
        [
            {"control_plane": True, "architecture": "amd64", "cpu": 1, "memory": "2G", "ephemeral-storage": "5G"},
            {"architecture": "amd64", "cpu": 4, "memory": "16G", "ephemeral-storage": "30G"},
        ],
        # Test cases for Linux node validation
        [
            {
                "architecture": "amd64",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
                "operating_system": "windows",
            }
        ],
        [
            {
                "architecture": "amd64",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
                "operating_system": "linux",
            },
            {
                "architecture": "arm64",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
                "operating_system": "windows",
            },
        ],
        [
            {
                "architecture": "amd64",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
                "operating_system": "linux",
            },
            {
                "architecture": "arm64",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
                "operating_system": "linux",
            },
        ],
    ],
    ids=[
        "none",
        "min reqs",
        "storage",
        "memory",
        "cpu",
        "architecture",
        "multi-node",
        "control-plane-multinode",
        "windows-only",
        "mixed-linux-windows",
        "all-linux-nodes",
    ],
    indirect=True,
)
@pytest.mark.parametrize(
    "kernel_version_check",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "storage_space_check",
    [
        True,
        False,
    ],
)
def test_check_nodes(mocked_node_client, kernel_version_check, storage_space_check):
    from azext_edge.edge.providers.check.base.node import check_nodes

    # no point in checking as_list is false since it just affects check manager
    result = check_nodes(
        as_list=True, kernel_version_check=kernel_version_check, storage_space_check=storage_space_check
    )
    assert result
    assert result["name"] == "evalClusterNodes"

    nodes = mocked_node_client.CoreV1Api().list_node.return_value.items
    evaluation = result["targets"]["cluster/nodes"]["_all_"]["evaluations"]
    if not nodes:
        assert result["status"] == "error"
        assert evaluation[0]["value"] == "No nodes detected."
        return

    # Validate Linux node requirements
    linux_nodes = [node for node in nodes if node.status.node_info.operating_system == "linux"]
    has_linux_nodes = len(linux_nodes) > 0

    # Check the Linux node evaluation in the result
    linux_evaluation = None
    for eval_item in evaluation:
        if "any(cluster/nodes, operating_system='linux')" in str(eval_item.get("value", {})):
            linux_evaluation = eval_item
            break

    assert linux_evaluation is not None, "Linux node evaluation should be present"
    assert linux_evaluation["value"]["any(cluster/nodes, operating_system='linux')"] == has_linux_nodes

    # Overall cluster target status should be success only if there are Linux nodes and regular node count is ok
    expected_cluster_status = "success" if has_linux_nodes else "error"
    assert result["targets"]["cluster/nodes"]["_all_"]["status"] == expected_cluster_status

    assert len(result["targets"]) == (len(nodes) + 1)
    table = result["targets"]["cluster/nodes"]["_all_"]["displays"][-1].renderable
    headers = [col.header for col in table.columns]
    expected_headers = ["Name", "Architecture"]
    if kernel_version_check:
        expected_headers.append("Kernel version")
    expected_headers.extend(["CPU (vCPU)", "Memory (GB)"])
    if storage_space_check:
        expected_headers.append("Ephemeral\nStorage (GB)")
    assert headers == expected_headers

    # the generator is weird
    unpacked_cols = [list(col.cells) for col in table.columns]

    # TODO - hacky index mapping for row/col
    name_idx = 0
    arch_idx = 1
    kernel_idx = 2
    cpu_idx = 3 if kernel_version_check else 2
    memory_idx = -2 if storage_space_check else -1
    storage_idx = -1

    # expected row
    assert "Minimum requirements" in unpacked_cols[name_idx][0]
    assert ", ".join(AIO_SUPPORTED_ARCHITECTURES) in unpacked_cols[arch_idx][0]
    if kernel_version_check:
        assert ACSA_MIN_NODE_KERNEL_VERSION in unpacked_cols[kernel_idx][0]
    if storage_space_check:
        assert MIN_NODE_STORAGE[:-1] in unpacked_cols[storage_idx][0]
    assert MIN_NODE_VCPU in unpacked_cols[cpu_idx][0]
    assert MIN_NODE_MEMORY[:-1] in unpacked_cols[memory_idx][0]

    for i in range(len(nodes)):
        node = nodes[i]
        name = node.metadata.name
        control_plane_node = node.metadata.labels and NODE_CONTROL_PLANE_LABEL in node.metadata.labels
        # first row is to show expected
        i = i + 1
        assert name in unpacked_cols[name_idx][i]
        arch = node.status.node_info.architecture
        assert arch in unpacked_cols[arch_idx][i]
        cpu = node.status.allocatable.get("cpu", 0)
        assert str(cpu) in unpacked_cols[cpu_idx][i]
        memory = node.status.allocatable.get("memory", 0)
        assert "%.2f" % (parse_quantity(memory) / DISPLAY_BYTES_PER_GIGABYTE) in unpacked_cols[memory_idx][i]
        if kernel_version_check:
            kernel_version = node.status.node_info.kernel_version
            assert kernel_version in unpacked_cols[kernel_idx][i]
        if storage_space_check:
            storage = node.status.allocatable.get("ephemeral-storage", 0)
            assert "%.2f" % (parse_quantity(storage) / DISPLAY_BYTES_PER_GIGABYTE) in unpacked_cols[storage_idx][i]

        assert f"cluster/nodes/{name}" in result["targets"]
        result_node = result["targets"][f"cluster/nodes/{name}"]["_all_"]

        # expected columns
        arch_col = 0
        kernel_col = 1
        cpu_col = 2 if kernel_version_check else 1
        memory_col = -2 if storage_space_check else -1
        storage_col = -1

        arch_status = arch in AIO_SUPPORTED_ARCHITECTURES
        assert result_node["conditions"][arch_col] == f"info.architecture in ({','.join(AIO_SUPPORTED_ARCHITECTURES)})"
        assert (
            result_node["evaluations"][arch_col]["status"] == "skipped"
            if control_plane_node
            else bool_to_status(arch_status)
        )
        assert result_node["evaluations"][arch_col]["value"]["info.architecture"] == arch

        cpu_status = cpu >= int(MIN_NODE_VCPU)
        assert result_node["conditions"][cpu_col] == f"allocatable.cpu>={MIN_NODE_VCPU}"
        assert (
            result_node["evaluations"][cpu_col]["status"] == "skipped"
            if control_plane_node
            else bool_to_status(cpu_status)
        )
        assert result_node["evaluations"][cpu_col]["value"]["allocatable.cpu"] == cpu

        kernel_status = False
        if kernel_version_check:
            semver = scoped_semver_import()
            kernel_version = ".".join(node.status.node_info.kernel_version.split(".")[:3])
            kernel_status = semver.parse(kernel_version, True) >= semver.parse(ACSA_MIN_NODE_KERNEL_VERSION, True)
            assert result_node["conditions"][kernel_col] == f"info.kernel_version>={ACSA_MIN_NODE_KERNEL_VERSION}"
            assert (
                result_node["evaluations"][kernel_col]["status"] == "skipped"
                if control_plane_node
                else bool_to_status(kernel_status)
            )
            assert (
                result_node["evaluations"][kernel_col]["value"]["info.kernel_version"]
                == node.status.node_info.kernel_version
            )

        storage_status = False
        if storage_space_check:
            storage_status = parse_quantity(storage) >= parse_quantity(MIN_NODE_STORAGE)
            assert result_node["conditions"][storage_col] == f"allocatable.ephemeral-storage>={MIN_NODE_STORAGE}"
            assert (
                result_node["evaluations"][storage_col]["status"] == "skipped"
                if control_plane_node
                else bool_to_status(storage_status)
            )
            assert (
                result_node["evaluations"][storage_col]["value"]["allocatable.ephemeral-storage"]
                == f"{int(parse_quantity(storage) / DISPLAY_BYTES_PER_GIGABYTE)}G"
            )

        memory_status = parse_quantity(memory) >= parse_quantity(MIN_NODE_MEMORY)
        assert result_node["conditions"][memory_col] == f"allocatable.memory>={MIN_NODE_MEMORY}"
        assert (
            result_node["evaluations"][memory_col]["status"] == "skipped"
            if control_plane_node
            else bool_to_status(memory_status)
        )
        assert (
            result_node["evaluations"][memory_col]["value"]["allocatable.memory"]
            == f"{int(parse_quantity(memory) / DISPLAY_BYTES_PER_GIGABYTE)}G"
        )

        overall_status = all(
            [
                arch_status,
                cpu_status,
                *([kernel_status] if kernel_version_check else []),
                *([storage_status] if storage_space_check else []),
                memory_status,
            ]
        )
        assert result_node["status"] == "skipped" if control_plane_node else bool_to_status(overall_status)


@pytest.mark.parametrize(
    "mocked_node_client, expected_status",
    [
        (
            [{
                "architecture": architecture,
                "operating_system": "linux",
                "cpu": 4,
                "memory": "16G",
                "ephemeral-storage": "30G",
            }],
            expected_status,
        )
        for architecture, expected_status in [
            ("amd64", "success"),
            ("arm64", "success"),
            ("riscv64", "error"),
        ]
    ],
    ids=["amd64", "arm64", "unsupported-architecture"],
    indirect=["mocked_node_client"],
)
def test_check_nodes_architecture(mocked_node_client, expected_status):
    from azext_edge.edge.providers.check.base.node import check_nodes

    result = check_nodes()
    node_name = mocked_node_client.CoreV1Api().list_node.return_value.items[0].metadata.name
    node_result = result["targets"][f"cluster/nodes/{node_name}"]["_all_"]

    assert node_result["evaluations"][0]["status"] == expected_status
    assert node_result["status"] == expected_status
    assert result["status"] == expected_status


def bool_to_status(status: bool):
    return "success" if status else "error"
