# Doorway node

The included ESP32 sketch is the OccupAI 0.1.39 queue-recovery revision. It samples an 8×8 ST time-of-flight sensor and estimates crossing direction from the progression through the monitored bands. When the receiver is unavailable, the node queues events for later delivery.

The project used a SATEL-VL53L7A breakout with the included adapted ST driver. See the [driver notes](libraries/TablePulse_VL53L7CX/TABLEPULSE_ADAPTATION.md) for the transport adaptation. The [configuration template](TablePulseNode/Config.example.h) shows the pin assignments and local server settings.

For a new installation, use the Arduino ESP32 board package and ArduinoJson 7. Register the node with a local receiver, create a private `Config.h` from the template, and enter its assigned identifier and credentials. Start the receiver with `python scripts/run_hardware.py` from the repository root. HTTPS requires the receiver certificate and its matching trust configuration on the node. Check orientation, capture an empty-doorway calibration and validate both crossing directions at the installation site.
