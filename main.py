"""Fajar Momentum sandbox entrypoint for predicted-crypto-race-02.

The grading sandbox is offline and secret-free. This program has exactly
one job: copy the committed bind receipt (PREDICTED.json, sitting beside
this file in the repository, mounted at /bot in the sandbox) to
/output/PREDICTED.json byte-for-byte, so two runs are identical.
The live trading bot is bot.py and runs on the entrant's own machine.
"""

import os
import shutil
import sys


def source_path():
    here = os.path.dirname(os.path.abspath(__file__))
    beside = os.path.join(here, "PREDICTED.json")
    if os.path.exists(beside):
        return beside
    return "/bot/PREDICTED.json"


def main():
    src = source_path()
    out_dir = "/output" if os.path.isdir("/output") else os.path.join(os.getcwd(), "output")
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    with open(src, "rb") as fh:
        payload = fh.read()
    tmp = dst + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
    os.replace(tmp, dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
