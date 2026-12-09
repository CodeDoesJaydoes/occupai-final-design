#!/usr/bin/env python3
"""Prepare a private ESP32 sketch for a registered doorway node."""
import argparse
import getpass
import hashlib
import hmac
import re
import sqlite3
import json
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT / "src"))
from occupancy_counter.hardware.server import load_credentials


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node",required=True)
    parser.add_argument("--provisioning-file",type=Path,help="Private setup JSON saved from Add doorway")
    parser.add_argument("--api-url",required=True,help="Laptop LAN address, e.g. http://192.168.1.100:8766")
    parser.add_argument("--wifi-ssid",default="CHANGE_ME")
    parser.add_argument("--prompt-password",action="store_true")
    parser.add_argument("--ca-file",type=Path)
    parser.add_argument("--side",type=int,choices=(4,8),default=8)
    parser.add_argument("--hz",type=int,default=None)
    parser.add_argument("--axis",choices=("rows","columns"),default="rows")
    parser.add_argument("--reverse",action="store_true")
    parser.add_argument("--room-side-three-bands",action="store_true",help="Trial layout: exclude frame-side quarter, entry toward raw row zero")
    parser.add_argument("--data-dir",type=Path,default=ROOT / "data/hardware")
    args=parser.parse_args()
    url=urlparse(args.api_url)
    if url.scheme not in ("http","https") or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error("API URL must be a plain http/https origin.")
    if url.scheme=="https" and not args.ca_file:
        parser.error("HTTPS needs --ca-file for server verification.")
    # One common rate lets the UI switch either resolution without changing timing.
    hz=args.hz if args.hz is not None else 15
    if not 1 <= hz <= (15 if args.side==8 else 60): parser.error("Invalid sensor frequency.")
    if not re.fullmatch(r"node-[1-9][0-9]*",args.node): parser.error("Use a registered node identity such as node-3.")
    if args.provisioning_file:
        device=json.loads(args.provisioning_file.read_text())
        if device.get("node_id")!=args.node or not isinstance(device.get("token"),str): parser.error("Setup file does not match this node.")
        with sqlite3.connect((args.data_dir / "tablepulse.sqlite3").resolve().as_uri()+"?mode=ro",uri=True) as db:
            row=db.execute("SELECT door_id,token_hash FROM devices WHERE node_id=? AND active=1",(args.node,)).fetchone()
        if not row or row[0]!=device.get("door_id") or not hmac.compare_digest(row[1],hashlib.sha256(device["token"].encode()).hexdigest()): parser.error("Setup file is not valid for an active registered node.")
    else:
        credentials=load_credentials(args.data_dir / "credentials.json")
        device=credentials["devices"].get(args.node)
        if not device: parser.error("Use --provisioning-file for a doorway registered in the workspace.")
    destination=ROOT / "firmware/builds" / args.node / "TablePulseNode"
    destination.mkdir(parents=True,exist_ok=True)
    source=ROOT / "firmware/TablePulseNode"
    for file in source.iterdir():
        if file.name!="Config.h" and file.is_file(): shutil.copy2(file,destination / file.name)
    password=getpass.getpass("Wi-Fi password (kept in private Config.h): ") if args.prompt_password else "CHANGE_ME"
    values={"WIFI_SSID":args.wifi_ssid,"WIFI_PASSWORD":password,"NODE_ID":args.node,"DOOR_ID":device["door_id"],"API_BASE_URL":args.api_url.rstrip("/"),"TIME_SERVER":url.hostname,"DEVICE_TOKEN":device["token"],"API_ROOT_CA":args.ca_file.read_text() if args.ca_file else ""}
    config="#pragma once\n// Private generated configuration. Do not commit or share.\n"
    config+="\n".join(f"#define {key} {json.dumps(value)}" for key,value in values.items())+"\n"
    config+=f"#define ALLOW_BENCH_HTTP {'true' if url.scheme=='http' else 'false'}\n#define SENSOR_SIDE {args.side}\n#define SENSOR_HZ {hz}\n#define TRAVEL_AXIS_ROWS {'true' if args.axis=='rows' else 'false'}\n#define REVERSE_DIRECTION {'true' if args.reverse else 'false'}\n"
    config+="#define FOREGROUND_MM 350\n#define PIN_SDA 21\n#define PIN_SCL 22\n#define PIN_PWR_EN 25\n#define PIN_LPN 26\n#define PIN_I2C_RST 27\n"
    config+=f"#define ROOM_SIDE_THREE_BANDS {'true' if args.room_side_three_bands else 'false'}\n"
    target=destination / "Config.h"
    fd=os.open(target,os.O_WRONLY | os.O_CREAT | os.O_TRUNC,0o600)
    with os.fdopen(fd,"w") as handle: handle.write(config)
    print(f"Prepared {args.node}: {destination}")
    if not args.prompt_password: print("Wi-Fi is not configured yet; enter it in Config.h or rerun with --prompt-password.")


if __name__=="__main__": main()
