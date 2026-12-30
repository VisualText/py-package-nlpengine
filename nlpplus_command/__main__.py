"""The ``nlpplus`` command, also ``python -m nlpplus_command``."""

import argparse
import sys
from typing import List, Optional

from . import convert


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nlpplus", description="Tools for NLP++ analyzers.")
    commands = parser.add_subparsers(dest="command", metavar="command")
    converter = commands.add_parser(
        "convert", help="convert analyzers to dot notation",
        description='Converts the NLP++ analyzers in a folder to dot notation: '
                    'L("con") becomes L.con, and N("pos",2) becomes N2.pos. '
                    'It first checks, on a copy, that each analyzer still gives '
                    'the same results. Then it asks before it changes anything. '
                    'The originals are saved in a backup folder.')
    convert.add_arguments(converter)
    args = parser.parse_args(argv)
    if args.command != "convert":
        parser.print_help()
        return 2
    return convert.run(args.folder, args.yes, args.no_check, args.ignore_pins)


if __name__ == "__main__":
    sys.exit(main())
