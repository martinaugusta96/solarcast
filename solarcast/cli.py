"""Command line entry point: python -m solarcast.cli {forecast,train,ingest,evaluate}"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import load_config
from .monitoring import alert, setup_logging
from .storage import get_storage


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="solarcast", description="Singapore solar irradiance forecast")
    p.add_argument("job", choices=["forecast", "train", "ingest", "evaluate"])
    p.add_argument("--config", help="path to config.yaml")
    p.add_argument("--storage-root", help="local folder or gs://bucket/prefix (overrides config)")
    p.add_argument("--now", help="pretend current time, UTC (for back-testing), e.g. 2026-06-06T00:00")
    p.add_argument("--force", action="store_true", help="ingest: re-process files already ingested")
    p.add_argument("--day", help="evaluate: forecast day to score, e.g. 2026-10-20 (default: newest day with ground data)")
    p.add_argument("--file", help="evaluate: score this forecast CSV (storage path or local file) instead")
    args = p.parse_args(argv)

    setup_logging()
    log = logging.getLogger("solarcast")
    try:
        cfg = load_config(args.config)
        if args.storage_root:
            cfg["storage_root"] = args.storage_root
        storage = get_storage(cfg["storage_root"])
        log.info("Storage: %s", storage)

        from . import evaluate, ground, jobs

        if args.job == "forecast":
            result = jobs.run_forecast(storage, cfg, args.now)
        elif args.job == "train":
            result = jobs.run_training(storage, cfg, args.now)
        elif args.job == "evaluate":
            result = evaluate.run_evaluation(storage, cfg, args.day, args.file)
        else:
            result = {"ingested": ground.ingest_new(storage, cfg, force=args.force)}
    except Exception:
        log.exception("Job %s failed", args.job)
        alert("job %s failed; see the error above", args.job)
        return 1  # non-zero exit marks the Cloud Run execution as failed
    log.info("Result: %s", json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
