"""__main__.py — CLI entry point for standalone cv-node."""

from __future__ import annotations

import logging
import signal
import sys

from cv_node.config import CvNodeConfig
from cv_node.service import CvNodeService


def main() -> int:
    cfg = CvNodeConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    service = CvNodeService(cfg)

    def _handle_sig(*_: object) -> None:
        service.request_stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    service.start(start_capture=True)
    service.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
