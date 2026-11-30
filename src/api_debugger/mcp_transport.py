"""Uvicorn configuration shared by the Streamable HTTP and private API servers."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import socket

from starlette.types import ASGIApp
from uvicorn import Config, Server
from uvicorn.config import LOGGING_CONFIG


def server_config(
    app: ASGIApp, *, host: str = "127.0.0.1", port: int = 0, standalone: bool = False,
) -> Config:
    logging_config = deepcopy(LOGGING_CONFIG)
    if standalone:
        # The SDK logs some rejected messages through the root logger.
        logging_config["handlers"]["discard"] = {"class": "logging.NullHandler"}
        logging_config["root"] = {"handlers": ["discard"]}
        logging_config["loggers"]["mcp"] = {"handlers": ["discard"], "propagate": False}
    return Config(
        app, host=host, port=port, log_level="critical", access_log=False,
        log_config=logging_config, proxy_headers=False, timeout_graceful_shutdown=1,
    )


def loopback_config(app: ASGIApp, port: int = 0, *, standalone: bool = False) -> Config:
    return server_config(app, host="127.0.0.1", port=port, standalone=standalone)


@asynccontextmanager
async def serve_loopback_mcp(app: ASGIApp):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = Server(loopback_config(app))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("mcp_start_failed")
                await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            await task
