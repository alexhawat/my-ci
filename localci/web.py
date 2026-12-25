"""Dashboard service entry point."""

import logging.config
import os
from ipaddress import ip_address
from pathlib import Path

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from localci.service_logs import retain_logs


def main():
    logging.config.dictConfig(LOGGING_CONFIG)
    retain_logs(Path(os.environ.get("LOCALCI_DATA", "/data")), "dashboard")
    # Trust forwarded clients and schemes only from explicitly configured ingress IPs.
    # Uvicorn otherwise implicitly trusts loopback, including direct local clients.
    proxies = [
        str(ip_address(host.strip()))
        for host in os.environ.get("FORWARDED_ALLOW_IPS", "").split(",")
        if host.strip()
    ]
    uvicorn.run(
        "localci.app:create_app",
        factory=True,
        forwarded_allow_ips=proxies,
        host="0.0.0.0",
        port=8787,
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
