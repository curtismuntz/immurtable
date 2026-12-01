"""Command-line entry point for immurtable."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from immurtable import __version__
from immurtable.deploy import DeploymentError
from immurtable.process import CommandError
from immurtable.state import LockHeldError, StateError
from immurtable.tofu import OpenTofuError
from immurtable.workflow import Workflow, WorkflowError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="immurtable")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--flake",
        type=Path,
        default=Path("."),
        metavar="PATH",
        help="deployment flake directory (default: current directory)",
    )
    parser.add_argument(
        "--engine-source",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--engine-nar-hash",
        help=argparse.SUPPRESS,
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("validate", help="check configuration without credentials")
    subcommands.add_parser("plan", help="show infrastructure and offline NixOS changes")
    subcommands.add_parser(
        "apply", help="approve and apply infrastructure and NixOS changes"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        arguments = build_parser().parse_args(argv)
    except SystemExit as error:
        return int(error.code)
    try:
        workflow = Workflow.from_flake_dir(
            arguments.flake,
            arguments.engine_source,
            arguments.engine_nar_hash,
        )
        if arguments.command == "apply":
            return workflow.apply(input)
        if arguments.command == "plan":
            return workflow.plan()
        return workflow.validate()
    except KeyboardInterrupt:
        print("immurtable: interrupted", file=sys.stderr)
        return 130
    except EOFError:
        print("immurtable: confirmation input ended", file=sys.stderr)
        return 1
    except (
        CommandError,
        DeploymentError,
        OpenTofuError,
        StateError,
        LockHeldError,
        WorkflowError,
        ValueError,
        OSError,
    ) as error:
        print(f"immurtable: {error}", file=sys.stderr)
        return 1


def entrypoint() -> None:
    raise SystemExit(main())
