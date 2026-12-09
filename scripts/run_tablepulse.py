#!/usr/bin/env python3
"""Launch the local OccupAI V3 room people-counting dashboard."""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from occupancy_counter.ui.tablepulse import create_server  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run OccupAI V3 on this laptop.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not 1 <= args.port <= 65535:
        raise SystemExit("Port must be between 1 and 65535.")
    server = create_server(PROJECT_ROOT, args.host, args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"OccupAI V3 is running at {url}")
    print("Press Control-C to stop it.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping OccupAI…")
    finally:
        server.RequestHandlerClass.engine.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
