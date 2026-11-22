"""Run the 'train' job. Equivalent to: python -m solarcast.cli train [options]"""
import sys

from solarcast.cli import main

if __name__ == "__main__":
    sys.exit(main(["train", *sys.argv[1:]]))
