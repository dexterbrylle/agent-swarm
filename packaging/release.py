"""Release helper: check a tag against pyproject.toml, or render the Homebrew formula."""

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORMULA = ROOT / "packaging" / "homebrew" / "agent-swarm.rb"


def check_version(version: str) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        sys.exit(f"Invalid version {version!r}; expected X.Y.Z")


def check_tag(tag: str) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    check_version(version)
    if tag != f"v{version}":
        sys.exit(f"Tag {tag!r} does not match pyproject.toml version {version!r}; expected 'v{version}'")


def render_formula(version: str, sha256: str) -> str:
    check_version(version)
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        sys.exit(f"Invalid sha256 {sha256!r}; expected 64 lowercase hex characters")
    text = FORMULA.read_text(encoding="utf-8")
    for pattern, value in (
        (r'^(  url "[^"]*/v)[^"/]+(\.tar\.gz")$', version),
        (r'^(  sha256 ")[^"]*(")$', sha256),
    ):
        text, count = re.subn(pattern, rf"\g<1>{value}\g<2>", text, flags=re.MULTILINE)
        if count != 1:
            sys.exit(f"Expected one line matching {pattern} in {FORMULA}, found {count}")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-tag", help="fail unless TAG is v + the project version").add_argument("tag")
    formula = commands.add_parser("formula", help="print the formula for a release")
    formula.add_argument("version")
    formula.add_argument("sha256")
    args = parser.parse_args()
    if args.command == "check-tag":
        check_tag(args.tag)
    else:
        sys.stdout.write(render_formula(args.version, args.sha256))


if __name__ == "__main__":
    main()
