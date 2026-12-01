from types import SimpleNamespace

import pytest
from immurtable import cli
from immurtable.deploy import DeploymentError
from immurtable.process import CommandError
from immurtable.state import LockHeldError, StateError
from immurtable.tofu import OpenTofuError
from immurtable.workflow import WorkflowError


def test_version_prints_package_version(capsys):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == "immurtable 0.1.0"


@pytest.fixture
def deployment_flake(tmp_path):
    (tmp_path / ".git").mkdir()
    flake = tmp_path / "deployments/example"
    flake.mkdir(parents=True)
    (flake / "flake.nix").write_text("{}")
    return flake


def test_subcommand_is_required(capsys):
    assert cli.main([]) == 2
    assert "required" in capsys.readouterr().err


@pytest.mark.parametrize("missing", [".git", "flake.nix"])
def test_refuses_invalid_deployment_flakes(deployment_flake, missing, capsys):
    target = (
        deployment_flake.parents[1] / missing
        if missing == ".git"
        else deployment_flake / missing
    )
    target.rmdir() if target.is_dir() else target.unlink()

    assert cli.main(["--flake", str(deployment_flake), "validate"]) == 1
    assert "deployment flake" in capsys.readouterr().err
    assert not (deployment_flake / ".state").exists()


@pytest.mark.parametrize("command", ["validate", "plan", "apply"])
def test_dispatches_selected_command_for_explicit_flake(
    deployment_flake, monkeypatch, command
):
    calls = []

    def run(*args):
        if command == "apply":
            assert args == (input,)
        else:
            assert not args
        calls.append(command)
        return 7

    def create(flake, engine_source, engine_nar_hash):
        assert flake == deployment_flake
        assert engine_source == "path:/engine-source"
        assert engine_nar_hash == "sha256-engine"
        return SimpleNamespace(**{command: run})

    monkeypatch.setattr(cli.Workflow, "from_flake_dir", create)
    assert (
        cli.main(
            [
                "--flake",
                str(deployment_flake),
                "--engine-source",
                "path:/engine-source",
                "--engine-nar-hash",
                "sha256-engine",
                command,
            ]
        )
        == 7
    )
    assert calls == [command]


@pytest.mark.parametrize(
    "error",
    [
        CommandError("command failed"),
        DeploymentError("deployment failed"),
        OpenTofuError("invalid output"),
        StateError("invalid journal"),
        LockHeldError("busy"),
        WorkflowError("missing host"),
        ValueError("invalid manifest"),
        OSError("filesystem failed"),
        EOFError(),
        KeyboardInterrupt(),
    ],
)
def test_domain_errors_have_one_concise_diagnostic(
    deployment_flake, monkeypatch, capsys, error
):
    def fail():
        raise error

    monkeypatch.setattr(
        cli.Workflow,
        "from_flake_dir",
        lambda _flake, _engine_source, _engine_nar_hash: SimpleNamespace(validate=fail),
    )
    assert cli.main(["--flake", str(deployment_flake), "validate"]) == (
        130 if isinstance(error, KeyboardInterrupt) else 1
    )
    output = capsys.readouterr()
    assert not output.out
    assert len(output.err.splitlines()) == 1
    assert output.err.startswith("immurtable:")
    assert "Traceback" not in output.err
