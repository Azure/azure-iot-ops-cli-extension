# coding=utf-8
# ----------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License file in the project root for license information.
# ----------------------------------------------------------------------------------------------

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from azure.cli.core import AzCli
from azure.cli.core._help import CliHelpFile
from knack.cli import CLI

from azext_edge import OpsExtensionCommandsLoader


@pytest.fixture
def command_help(tmp_path):
    cli = AzCli.__new__(AzCli)
    CLI.__init__(cli, cli_name="az", config_dir=str(tmp_path))
    cli.cloud = Mock(profile="latest")
    loader = OpsExtensionCommandsLoader(cli)
    cli.invocation = SimpleNamespace(commands_loader=loader)
    loader.load_command_table([])
    return SimpleNamespace(cli_ctx=cli)


@pytest.mark.parametrize(
    "command,replacement",
    [
        ("device endpoint inbound add", "device endpoint inbound apply"),
        ("device endpoint inbound add media", "device endpoint inbound apply"),
        ("asset custom", "asset"),
        ("asset opcua create", "asset"),
        ("asset media stream", "asset"),
        ("asset media stream add", "asset stream"),
        ("asset media stream update", "asset stream"),
    ],
)
def test_connector_specific_help_shows_replacement(command_help, command, replacement):
    help_file = CliHelpFile(command_help, f"iot ops ns {command}")
    deprecation = help_file.deprecate_info
    assert deprecation is not None
    assert not deprecation.hidden()
    assert not deprecation.expired()
    message = deprecation.message
    assert "deprecated" in message
    assert f"Use 'az iot ops ns {replacement}' instead." in message
    loader = command_help.cli_ctx.invocation.commands_loader
    target = deprecation.redirect.removeprefix("az ")
    assert target in loader.command_table or target in loader.command_group_table


@pytest.mark.parametrize(
    "command",
    ["device endpoint inbound apply", "asset create", "asset update", "asset stream add"],
)
def test_generalized_help_is_not_deprecated(command_help, command):
    assert CliHelpFile(command_help, f"iot ops ns {command}").deprecate_info is None
