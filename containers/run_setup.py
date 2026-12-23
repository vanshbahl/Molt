"""Run a manifest's image-scoped setup commands during the image build.

Reads setup_commands.json (a list of argv lists) next to this file and runs
each one without a shell, stopping at the first failure. Kept compatible with
Python 3.6 because it runs under the repository's own Python version.
"""

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    with open(os.path.join(HERE, "setup_commands.json")) as handle:
        commands = json.load(handle)
    for argv in commands:
        print("setup: " + json.dumps(argv), flush=True)
        code = subprocess.call(argv)
        if code != 0:
            print("setup command failed with exit code %d" % code, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
