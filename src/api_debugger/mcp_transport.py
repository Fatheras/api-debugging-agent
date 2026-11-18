"""Uvicorn configuration shared by the local Streamable HTTP servers."""

from copy import deepcopy

from starlette.types import ASGIApp
from uvicorn import Config
from uvicorn.config import LOGGING_CONFIG


def loopback_config(app: ASGIApp, port: int = 0, *, standalone: bool = False) -> Config:
    logging_config = deepcopy(LOGGING_CONFIG)
    if standalone:
        # The SDK logs some rejected messages through the root logger.
        logging_config["handlers"]["discard"] = {"class": "logging.NullHandler"}
        logging_config["root"] = {"handlers": ["discard"]}
        logging_config["loggers"]["mcp"] = {"handlers": ["discard"], "propagate": False}
    return Config(
        app, host="127.0.0.1", port=port, log_level="critical", access_log=False,
        log_config=logging_config, proxy_headers=False, timeout_graceful_shutdown=1,
    )
