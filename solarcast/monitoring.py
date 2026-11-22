"""Logging set-up and admin alerts.

In Cloud Run, every log line is written to stdout as JSON so Cloud Logging records its
severity. Irregularities are logged at ERROR with the SOLARCAST_ALERT tag; the Cloud
Monitoring policy created by deploy/deploy_gcp.sh (ALERT_EMAIL) e-mails the admin on any
ERROR from a solarcast job, including a job that crashes.
"""
from __future__ import annotations

import json
import logging
import os
import sys

ALERT_TAG = "SOLARCAST_ALERT"
log = logging.getLogger("solarcast.alert")


def alert(message: str, *args) -> None:
    """Report an irregularity to the admin (ERROR severity in Cloud Logging)."""
    log.error(ALERT_TAG + ": " + message, *args)


class JsonFormatter(logging.Formatter):
    """One JSON object per line, the structured-logging format Cloud Logging understands."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        return json.dumps({"severity": record.levelname, "message": message, "logger": record.name})


def in_cloud_run() -> bool:
    return bool(os.environ.get("CLOUD_RUN_JOB"))


def setup_logging(json_logs: bool | None = None) -> None:
    json_logs = in_cloud_run() if json_logs is None else json_logs
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_logs
                         else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
