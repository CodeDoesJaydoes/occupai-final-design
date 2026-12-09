# ST driver adaptation

Source: STM32duino VL53L7CX 1.0.3 from the official Arduino library index / ST
repository https://github.com/stm32duino/VL53L7CX . Original licensing and notices
remain in the copied source files.

Changes: library.properties adds the ESP32 architecture; vl53l7cx_platform.cpp
checks short writes and intermediate transmission errors, and replaces unbounded
read loops with explicit register-addressed, bounded chunks that reject missing
bytes. A missing sensor now returns an error instead of retrying indefinitely.
Supply this directory explicitly with Arduino CLI --library when compiling.
Physical ESP32/I2C verification is still required after successful compilation.
