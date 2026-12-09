"""Operator-authorised node registration; tokens are returned once, stored as hashes."""
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3

from .store import APIError, ClosingConnection


def register_doorway(root: Path, payload: dict, authorization: str):
    directory = root / 'data/hardware'
    try:
        credentials = json.loads((directory / 'credentials.json').read_text())
    except (OSError, ValueError):
        raise APIError('Start the sensor service once before registering a doorway.', 409)
    token = authorization.removeprefix('Bearer ') if authorization.startswith('Bearer ') else ''
    if not token or not hmac.compare_digest(token, credentials['admin_token']):
        raise APIError('Enter a valid local operator token.', 401)
    name, room = payload.get('name'), payload.get('room_id')
    if not isinstance(name,str) or not 1 <= len(name.strip()) <= 80:
        raise APIError('Enter a doorway name of 1 to 80 characters.')
    if not isinstance(room,str) or not 1 <= len(room) <= 128:
        raise APIError('Choose a valid room.')
    device_token = secrets.token_urlsafe(32)
    path = directory / 'tablepulse.sqlite3'
    try:
        # mode=rw refuses to create an empty/unconfigured sensor database.
        with sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True,timeout=3,factory=ClosingConnection) as db:
            db.execute('PRAGMA foreign_keys=ON');db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM rooms WHERE room_id=?',(room,)).fetchone():
                raise APIError('Room is no longer available.',404)
            if db.execute('SELECT 1 FROM doors WHERE room_id=? AND lower(name)=lower(?)',(room,name.strip())).fetchone():
                raise APIError('A doorway with this name already exists.',409)
            numbers = [int(m.group(1)) for (node,) in db.execute('SELECT node_id FROM devices') if (m:=re.fullmatch(r'node-(\d+)',node))]
            n = max(numbers, default=0)+1
            while db.execute('SELECT 1 FROM doors WHERE door_id=?',(f'door-{n}',)).fetchone(): n+=1
            node, door = f'node-{n}', f'door-{n}'
            db.execute('INSERT INTO doors VALUES (?,?,?)',(door,room,name.strip()))
            db.execute('INSERT INTO devices(node_id,door_id,token_hash,active) VALUES (?,?,?,1)',(node,door,hashlib.sha256(device_token.encode()).hexdigest()))
    except sqlite3.Error:
        raise APIError('Could not register the doorway. Check the local sensor database.',503)
    return {'ok':True,'node_id':node,'door_id':door,'name':name.strip(),'room_id':room,
            'provisioning':{'schema_version':1,'node_id':node,'door_id':door,'room_id':room,'token':device_token},
            'message':'Registered locally. Save the private setup file, then configure the ESP32. It remains offline until its first heartbeat.'}
