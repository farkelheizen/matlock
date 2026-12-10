from __future__ import annotations

import argparse
import ipaddress
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from types import FrameType

from matlock_cli import AppConfig, ConfigurationError, build_services, load_config
from matlock_models import IngestReport


class DemoConfigurationError(ValueError):
    pass


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _authentication_mode(*, google_enabled: bool, bearer_enabled: bool) -> str:
    if google_enabled:
        return "OIDC-enabled"
    if bearer_enabled:
        return "bearer-only"
    raise DemoConfigurationError("The selected profile must enable OIDC or bearer authentication.")


def _load_profile() -> AppConfig:
    try:
        config = load_config(env=os.environ)
    except ConfigurationError:
        raise DemoConfigurationError(
            "The selected local Matlock profile is invalid; inspect it privately."
        ) from None
    if config.mcp is None:
        raise DemoConfigurationError("The selected local profile must enable the MCP server.")
    if not _is_loopback_host(config.mcp.transport.host):
        raise DemoConfigurationError("This demo only starts an MCP server on loopback.")
    _authentication_mode(
        google_enabled=config.mcp.google_enabled,
        bearer_enabled=config.mcp.bearer_enabled,
    )
    return config


def _report_ingest(report: IngestReport) -> None:
    print(
        "Ingestion: "
        f"{report.processed} processed, {report.skipped} unchanged, "
        f"{report.removed} removed, {len(report.failures)} failed.",
        flush=True,
    )


def _watcher_worker() -> int:
    stop_event = Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        config = _load_profile()
        with build_services(
            config,
            initialize_scan=config.scan.disclosure_enabled,
        ) as services:
            services.watcher.run(stop_event, on_report=_report_ingest)
    except (ConfigurationError, DemoConfigurationError) as exc:
        print(f"Ingestion watcher cannot start: {exc}", file=sys.stderr)
        return 2
    return 0


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _run_demo(config: AppConfig) -> int:
    assert config.mcp is not None
    mode = _authentication_mode(
        google_enabled=config.mcp.google_enabled,
        bearer_enabled=config.mcp.bearer_enabled,
    )
    watcher_command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--watcher-worker",
    ]
    watcher: subprocess.Popen[bytes] | None = None
    server: subprocess.Popen[bytes] | None = None
    try:
        watcher = subprocess.Popen(watcher_command)
        server = subprocess.Popen([sys.executable, "-m", "matlock_cli", "mcp"])
        print(
            f"Starting local MCP ({mode}) with concurrent ingestion; press Ctrl-C to stop.",
            flush=True,
        )
        while True:
            server_status = server.poll()
            if server_status is not None:
                return server_status
            watcher_status = watcher.poll()
            if watcher_status is not None:
                print("Ingestion watcher stopped; stopping the MCP server.", file=sys.stderr)
                return watcher_status
            time.sleep(0.2)
    except KeyboardInterrupt:
        return 0
    finally:
        _stop_process(server)
        _stop_process(watcher)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the locally configured MCP server alongside continuous ingestion."
    )
    parser.add_argument("--watcher-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.watcher_worker:
        return _watcher_worker()
    try:
        return _run_demo(_load_profile())
    except DemoConfigurationError as exc:
        print(f"Demo cannot start: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
