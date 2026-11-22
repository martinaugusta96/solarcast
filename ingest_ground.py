"""Run the 'ingest' job. Equivalent to: python -m solarcast.cli ingest [options]"""
import sys

from solarcast.cli import main

if __name__ == "__main__":
    sys.exit(main(["ingest", *sys.argv[1:]]))
