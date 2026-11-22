"""Run the 'evaluate' job. Equivalent to: python -m solarcast.cli evaluate [options]"""
import sys

from solarcast.cli import main

if __name__ == "__main__":
    sys.exit(main(["evaluate", *sys.argv[1:]]))
