"""Shared planning command entry point."""
from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

import uvicorn

from adaptive_planning.admin import initialize_installation
from adaptive_planning.app import PlanningService, build_app
from adaptive_planning.config import Config, LAN_CONTAINER_PORT, load_config
from adaptive_planning.core import MAX_FILE_BYTES
from adaptive_planning.plans import to_jsonable
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, parse_command


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default error includes rejected peer input.
        self.exit(2, "Invalid command. Use adaptive-planning --help.\n")


def build_server(config: Config) -> uvicorn.Server:
    app = build_app(config)
    try:
        return uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=urlsplit(config.base_url).port,
                                            access_log=False, proxy_headers=False, lifespan="on"))
    except BaseException:
        app.state.close()
        raise


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DomainError("invalid", "Duplicate command fields")
        result[key] = value
    return result


def repair_resource_device(config: Config) -> None:
    """Local operator route. Never initialize missing authority or publish input grants."""
    raw = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise DomainError("invalid", "Operator command exceeds the input bound")
    try:
        command = parse_command(json.loads(raw, object_pairs_hook=_unique_fields))
    except (ValueError, UnicodeError, RecursionError):
        raise DomainError("invalid", "Operator command is invalid") from None
    if command.kind != "reconcile_resources" or command.payload.get("device_correction") is None:
        raise DomainError("invalid", "The operator route requires explicit device correction")
    database = config.data_dir / "planning.sqlite"
    try:
        observed = database.lstat()
    except OSError:
        raise DomainError("not_initialized", "An existing installation is required") from None
    if not stat.S_ISREG(observed.st_mode) or observed.st_size == 0:
        raise DomainError("not_initialized", "An existing regular installation is required")
    clock = lambda: datetime.now(timezone.utc)
    store = Store(database, clock, require_existing=True)
    try:
        service = PlanningService(store, base_url=config.lan_base_url or config.base_url,
                                  clock=clock, stale_seconds=config.stale_seconds)
        receipt = service.execute(command)
        print(json.dumps({"committed": to_jsonable(receipt.committed),
                          "current_metadata": to_jsonable(receipt.current_metadata),
                          "replayed": receipt.replayed}))
    finally:
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog="adaptive-planning", description="Shared adaptive planning service")
    parser.add_argument("command", choices=("init", "serve", "repair-resource-device"))
    arguments = parser.parse_args(argv)
    try:
        config = load_config(os.environ)
        if arguments.command == "init":
            initialize_installation(config)
            print("Installation initialized.")
        elif arguments.command == "repair-resource-device":
            repair_resource_device(config)
        else:
            server = build_server(config)
            try:
                if config.loopback_published and config.lan_base_url:
                    with socket.create_server(("0.0.0.0", server.config.port)) as local, \
                            socket.create_server(("0.0.0.0", LAN_CONTAINER_PORT)) as lan:
                        server.run(sockets=[local, lan])
                else:
                    server.run()
            finally:
                server.config.app.state.close()
    except DomainError as error:
        if arguments.command == "repair-resource-device":
            public_codes = {"not_initialized", "invalid", "forbidden", "stale", "conflict",
                            "held", "stale_epoch", "busy", "resource_conflict", "fenced", "not_found"}
            code = error.code if error.code in public_codes else "operation_failed"
            print(f"Resource correction failed: {code}.", file=sys.stderr)
            return 1
        code = error.code if error.code in {"not_initialized", "insecure_credential", "invalid_credential",
                                           "invalid_config", "init_failed"} else "startup_failed"
        print(f"Service startup failed: {code}.", file=sys.stderr)
        return 1
    except Exception:
        print("Service startup failed: internal_error.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
