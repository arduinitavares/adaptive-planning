"""Shared planning command entry point."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import socket
import stat
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Sequence
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import uvicorn
    from adaptive_planning.config import Config

_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "uvicorn": ("uvicorn", None),
    "initialize_installation": ("adaptive_planning.admin", "initialize_installation"),
    "PlanningService": ("adaptive_planning.app", "PlanningService"),
    "build_app": ("adaptive_planning.app", "build_app"),
    "Config": ("adaptive_planning.config", "Config"),
    "LAN_CONTAINER_PORT": ("adaptive_planning.config", "LAN_CONTAINER_PORT"),
    "load_config": ("adaptive_planning.config", "load_config"),
    "MAX_FILE_BYTES": ("adaptive_planning.core", "MAX_FILE_BYTES"),
    "to_jsonable": ("adaptive_planning.plans", "to_jsonable"),
    "Store": ("adaptive_planning.store", "Store"),
    "DomainError": ("adaptive_planning.types", "DomainError"),
    "parse_command": ("adaptive_planning.types", "parse_command"),
}


def _load(name: str):
    if name in globals():
        return globals()[name]
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = spec
    module = importlib.import_module(module_name)
    return module if attr is None else getattr(module, attr)


def __getattr__(name: str):
    return _load(name)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default error includes rejected peer input.
        self.exit(2, "Invalid command. Use adaptive-planning --help.\n")


def build_server(config: Config) -> uvicorn.Server:
    uvicorn_mod = _load("uvicorn")
    app = _load("build_app")(config)
    try:
        return uvicorn_mod.Server(uvicorn_mod.Config(app, host="0.0.0.0", port=urlsplit(config.base_url).port,
                                                     access_log=False, proxy_headers=False, lifespan="on"))
    except BaseException:
        app.state.close()
        raise


def _unique_fields(pairs):
    DomainError = _load("DomainError")
    result = {}
    for key, value in pairs:
        if key in result:
            raise DomainError("invalid", "Duplicate command fields")
        result[key] = value
    return result


def repair_resource_device(config: Config) -> None:
    """Local operator route. Never initialize missing authority or publish input grants."""
    DomainError = _load("DomainError")
    MAX_FILE_BYTES = _load("MAX_FILE_BYTES")
    parse_command = _load("parse_command")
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
    Store = _load("Store")
    PlanningService = _load("PlanningService")
    to_jsonable = _load("to_jsonable")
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
        config = _load("load_config")(os.environ)
        if arguments.command == "init":
            _load("initialize_installation")(config)
            print("Installation initialized.")
        elif arguments.command == "repair-resource-device":
            repair_resource_device(config)
        else:
            server = build_server(config)
            try:
                if config.loopback_published and config.lan_base_url:
                    lan_port = _load("LAN_CONTAINER_PORT")
                    with socket.create_server(("0.0.0.0", server.config.port)) as local, \
                            socket.create_server(("0.0.0.0", lan_port)) as lan:
                        server.run(sockets=[local, lan])
                else:
                    server.run()
            finally:
                server.config.app.state.close()
    except Exception as error:
        DomainError = _load("DomainError")
        if isinstance(error, DomainError):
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
        print("Service startup failed: internal_error.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
