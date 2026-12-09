#pragma once
// Use scripts/prepare_node.py to create a private, node-specific Config.h.
#define WIFI_SSID "CHANGE_ME"
#define WIFI_PASSWORD "CHANGE_ME"
#define NODE_ID "node-1"
#define DOOR_ID "door-1"
#define API_BASE_URL "http://192.168.1.100:8766"
#define TIME_SERVER "192.168.1.100"
#define DEVICE_TOKEN "CHANGE_ME"
#define API_ROOT_CA ""
// HTTP is allowed only for an isolated bench LAN. HTTPS verifies API_ROOT_CA.
#define ALLOW_BENCH_HTTP true
#define SENSOR_SIDE 8
#define SENSOR_HZ 10
// Change after checking zone orientation with the serial diagnostic output.
#define TRAVEL_AXIS_ROWS true
#define REVERSE_DIRECTION false
// Opt-in trial: ignore the frame-side quarter; entry travels raw row 2 -> 1 -> 0.
#define ROOM_SIDE_THREE_BANDS false
#define FOREGROUND_MM 350
#define PIN_SDA 33
#define PIN_SCL 32
#define PIN_PWR_EN 25
#define PIN_LPN 26
#define PIN_I2C_RST 27
