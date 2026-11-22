"""Run the 'forecast' job. Equivalent to: python -m solarcast.cli forecast [options]"""
import sys

from solarcast.cli import main

if __name__ == "__main__":
    sys.exit(main(["forecast", *sys.argv[1:]]))
