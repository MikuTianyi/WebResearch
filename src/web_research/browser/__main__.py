"""CLI for controlled browser experiments only."""

import argparse
import sys
from dataclasses import asdict
from pathlib import Path

from ..models import ResearchError
from ..storage import encode
from . import CHANNELS, SAMPLES, STRATEGIES, run_demo


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--case", choices=tuple(SAMPLES), required=True)
    parser.add_argument("--strategy", choices=STRATEGIES, default="auto")
    parser.add_argument("--channel", choices=CHANNELS, default="chrome")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = run_demo(args.case, strategy=args.strategy, channel=args.channel, out=args.out)
    except ResearchError as exc:
        print(exc.reason, file=sys.stderr)
        return 1
    except OSError:
        print("storage_error", file=sys.stderr)
        return 1
    sys.stdout.reconfigure(encoding="utf8")
    sys.stdout.write(encode(asdict(report)))
    return {"complete": 0, "partial": 2, "failed": 1, "cancelled": 130}[report.status]


if __name__ == "__main__":
    raise SystemExit(main())
