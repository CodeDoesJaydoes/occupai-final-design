#!/usr/bin/env python3
"""Start the doorway backend without loading camera or AI dependencies."""
import argparse
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from occupancy_counter.hardware.server import create_hardware_server
from occupancy_counter.hardware.local_time import create_local_time_server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data/hardware")
    parser.add_argument("--tls-cert")
    parser.add_argument("--tls-key")
    parser.add_argument("--allow-insecure-lan", action="store_true")
    parser.add_argument("--lan-tls-port", type=int, help="Additional encrypted sensor listener; dashboard stays on localhost HTTP")
    parser.add_argument("--local-time-port", type=int, help="LAN SNTP listener using laptop UTC; ESP32 expects UDP 123")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be in 1..65535.")
    server = lan = local_time = None
    try:
        if args.local_time_port is not None and not 1 <= args.local_time_port <= 65535:
            raise ValueError("Local time port must be in 1..65535.")
        if args.lan_tls_port and (args.host not in ("127.0.0.1", "localhost") or not args.tls_cert or not args.tls_key or not 1 <= args.lan_tls_port <= 65535):
            raise ValueError("--lan-tls-port requires a localhost dashboard, certificate/key, and valid port.")
        server = create_hardware_server(args.data_dir, args.host, args.port, None if args.lan_tls_port else args.tls_cert, None if args.lan_tls_port else args.tls_key, args.allow_insecure_lan)
        lan = create_hardware_server(args.data_dir, "0.0.0.0", args.lan_tls_port, args.tls_cert, args.tls_key, preview=server.preview) if args.lan_tls_port else None
        local_time = create_local_time_server(port=args.local_time_port) if args.local_time_port else None
    except (ValueError, OSError) as exc:
        for listener in (local_time, lan, server):
            if listener is not None:
                listener.server_close()
        parser.error(str(exc))
    scheme = "https" if args.tls_cert and not lan else "http"
    print(f"TablePulse sensor dashboard: {scheme}://{args.host}:{server.server_port}", flush=True)
    print(f"Local credentials: {args.data_dir / 'credentials.json'}", flush=True)
    print("AI training is paused. Occupancy needs a manual starting count.", flush=True)
    if lan:
        threading.Thread(target=lan.serve_forever,daemon=True).start()
        print(f"Encrypted sensor listener: HTTPS port {args.lan_tls_port}",flush=True)
    if local_time:
        threading.Thread(target=local_time.serve_forever, daemon=True).start()
        print(f"Local laptop time: SNTP UDP port {args.local_time_port}; check laptop date/time before testing", flush=True)
    if args.allow_insecure_lan and not args.tls_cert:
        print("Bench mode: HTTP credentials are unencrypted; use only an isolated trusted LAN.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if local_time:
            local_time.shutdown()
            local_time.server_close()
        if lan:
            lan.shutdown()
            lan.server_close()
        server.server_close()


if __name__ == "__main__":
    main()
