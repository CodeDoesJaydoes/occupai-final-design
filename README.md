# OccupAI

OccupAI is my final-year engineering design project for monitoring room occupancy and supporting venue planning. It combines an ESP32 doorway counter, local camera inference, a Python dashboard and a forecasting workspace.

**Jayden Jansen · Final-year engineering design project**

## Design 3 portfolio

- [Engineering report extract (PDF)](docs/design-3/occupai-design-3-report-extract.pdf) covers the problem definition, requirements, architecture, sensing, camera evaluation, API and forecasting.
- [Final A1 poster (PDF)](docs/design-3/occupai-design-3-poster.pdf) summarises the project and the later doorway evaluation.
- [Technical presentation (PDF)](docs/design-3/occupai-design-3-presentation.pdf) contains the eight Design 3 slides as a static copy.

These documents record the academic design at the time of submission. The report and slides use the earlier 4×4 sensing configuration. The source in this repository includes a later 8×8 firmware revision. The final poster reports the later doorway evaluation with documented misses.

## What I built

| Component | Engineering work |
| --- | --- |
| [Doorway firmware](firmware/TablePulseNode) | Uses an 8×8 time-of-flight sensor to recognise directional crossings. Tracks sensor quality and queues count events for retry when connectivity drops. |
| [Event receiver](src/occupancy_counter/hardware) | Accepts authenticated doorway events, deduplicates retries, and records counts and operator corrections in SQLite. |
| [Dashboard](src/occupancy_counter/ui) | Shows live status, count history and separate totals for people seen by the camera and people counted through the doorway. |
| [Camera inference](src/occupancy_counter/vision) | Runs person detection locally and stabilises visible-person counts across frames. The [native runtime source](native_runtime) includes a C++ inference path. |
| [Forecasting and planning](src/occupancy_counter/forecasting) | Builds half-hour outlooks with operating hours, event inputs, coverage information and forecast history. |

The two counting methods answer different questions. The doorway estimate depends on the starting headcount and recorded entries and exits. The camera count depends on the field of view and current detections. The dashboard keeps each measure visible so an operator can investigate discrepancies.

## Run the demo

Use Python 3.11 or 3.12. The planning demo runs on localhost with synthetic data and needs no camera, sensor or model weights.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python scripts/run_planning_showcase.py
```

Open [localhost:8780](http://localhost:8780) and use `manager` for both the username and password. These are demo credentials. The date, example counts and forecasts are fixed so the same scenario can be replayed. The demo writes its generated state under `data/`.

For the main dashboard on localhost, run `python scripts/run_tablepulse.py`. Camera inference requires the dependencies in `requirements-inference.txt` and a compatible checkpoint. The ESP32 workflow requires an Arduino ESP32 toolchain, ArduinoJson, the included sensor library and your own device configuration. See the [firmware setup notes](firmware/README.md).

## Evaluation

The public restaurant benchmark evaluated a separate forecasting task using daily visitor totals for one venue. On 23 common evaluation dates, SARIMAX achieved an MAE of **5.48 visitors/day**, compared with **6.74** for repeating the previous week's count. Its normalised MAE was **40.38%**, above the project target of **12%**. The prior-week baseline performed better on the weekend subset. These results apply to the restaurant benchmark. Room-occupancy forecast accuracy and real-world counting accuracy require separate measurements.

The [tests](tests) exercise software behaviour such as crossing direction, duplicate events, count adjustments and forecast coverage. Run them from the repository root.

```sh
python -m unittest discover -s tests
```

The sensor library retains its [upstream license](firmware/libraries/TablePulse_VL53L7CX/LICENSE.md).
