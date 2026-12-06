"""
    Tests for :class:`MacosSshCommandRunner`.

    The SSH runner is a skeleton whose dispatch raises
    :class:`NotImplementedError`, so it declares no foundations 1.4.0
    runner capability.
"""

from ccai import testbase

from ccai.interfaces.icommandrunner import (
    RunnerCapabilities,
    runner_capabilities,
)

from ccai.sysman.macos.runners.ssh import (
    MacosSshCommandRunner,
    MacosSshRunnerConfig,
)


def test_ssh_runner_declares_no_capability():
    """
        W11 F2: the skeleton SSH runner declares nothing, so every flag
        read through :func:`runner_capabilities` is False.
    """
    runner = MacosSshCommandRunner(MacosSshRunnerConfig(host="h"))
    declared = runner_capabilities(runner)
    testbase.assert_equal(declared, RunnerCapabilities())
    testbase.assert_false(declared.private_stdin)
    testbase.assert_false(declared.binary_stdin)
    testbase.assert_false(declared.streaming_output)
    testbase.assert_false(declared.secret_args)
    return
