import argparse
from pathlib import Path
import sys

from .config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Uruguay Registro Civil appointment watcher")
    commands = parser.add_subparsers(required=True)
    check = commands.add_parser("check-config", help="validate a v4 monitor configuration")
    check.add_argument("config", type=Path, metavar="YAML")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    print(f"Configuration OK ({config.booking.mode}, {', '.join(config.notifications.channels)}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
