"""Authenticated fixture for existing HTTP tests; disposable roots only."""
from occupancy_counter.ui.auth import COOKIE_NAME


def session_headers(server):
    token = server.access.create_account("synthetic-operator", "synthetic-fixture-password-2026")
    return {"Cookie": f"{COOKIE_NAME}_{server.server_port}={token}"}
