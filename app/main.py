"""Application entrypoint."""

from __future__ import annotations

import logging

import uvicorn

from app import config


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    uvicorn.run(
        "app.web:app",
        host="0.0.0.0",
        port=config.WEB_PORT,
        log_level=config.LOG_LEVEL.lower(),
    )


if __name__ == "__main__":
    main()
