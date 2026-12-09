"""Minimal LAN-only SNTP responder using the operator-maintained laptop clock.

This supplies clock bootstrap for local TLS, not an internet-disciplined accuracy
claim. NTP is unauthenticated; use the same trusted isolated LAN as the nodes.
Only exact 48-byte NTPv3/v4 client requests receive an equal-size response.
"""
import socketserver
import struct
import time

NTP_EPOCH_OFFSET = 2208988800


def timestamp(unix_seconds):
    seconds = int(unix_seconds)
    fraction = int((unix_seconds - seconds) * (1 << 32))
    return struct.pack("!II", (seconds + NTP_EPOCH_OFFSET) & 0xffffffff, fraction)


def reply(request, received, sent):
    if len(request) != 48 or request[0] & 7 != 3:
        return None
    version = (request[0] >> 3) & 7
    if version not in (3, 4):
        return None
    packet = bytearray(48)
    packet[0] = (version << 3) | 4
    # A locally maintained reference, not a claimed GPS/atomic stratum-one clock.
    packet[1:4] = bytes((10, 6, 236))  # stratum, poll, signed precision -20
    struct.pack_into("!I", packet, 8, 1 << 16)  # conservative one-second dispersion
    packet[12:16] = b"LOCL"
    packet[16:24] = timestamp(received)
    packet[24:32] = request[40:48]  # echo client transmit as origin for matching
    packet[32:40] = timestamp(received)
    packet[40:48] = timestamp(sent)
    return bytes(packet)


class LocalTimeHandler(socketserver.BaseRequestHandler):
    def handle(self):
        received = time.time()
        request, transport = self.request
        response = reply(request, received, time.time())
        if response is not None:
            transport.sendto(response, self.client_address)


def create_local_time_server(host="0.0.0.0", port=123):
    return socketserver.UDPServer((host, port), LocalTimeHandler)
