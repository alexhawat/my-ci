"""Dashboard service entry point."""

import logging.config
import os
from pathlib import Path

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from localci.service_logs import retain_logs


def main():
    logging.config.dictConfig(LOGGING_CONFIG)
    retain_logs(Path(os.environ.get("LOCALCI_DATA", "/data")), "dashboard")
    uvicorn.run(
        "localci.app:create_app", factory=True, host="0.0.0.0", port=8787, access_log=False, log_config=None
    )


if __name__ == "__main__":
    main()
