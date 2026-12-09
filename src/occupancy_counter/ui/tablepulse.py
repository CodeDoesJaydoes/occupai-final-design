"""OccupAI: local doorway occupancy, camera observations and planning."""

from __future__ import annotations

import io
import hashlib
import ipaddress
import json
import mimetypes
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, parse_qs

from occupancy_counter.vision.room_count import StableRoomCounter
from occupancy_counter.vision.ignore_regions import validate_regions, person_is_ignored
from occupancy_counter.ui.auth import WorkspaceAccess, AccessError, COOKIE_NAME


def count_source_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    """Use doorway occupancy by default while preserving explicit source scopes."""
    scoped = dict(payload)
    scoped.setdefault('source', 'sensor')
    scoped.setdefault('target', 'people_present' if scoped['source'] == 'sensor' else 'camera_visible_people')
    return scoped


@dataclass(frozen=True)
class ModelOption:
    """One checkpoint available to the dashboard."""

    id: str
    label: str
    path: str
    size_mb: float
    kind: str = "detector"
    experimental: bool = False
    default_confidence: float = 0.35
    default_imgsz: int = 416
    default_iou: float = 0.70
    preferred: bool = False
    provenance: str = "local"


@dataclass(frozen=True)
class DashboardSettings:
    """Validated runtime controls supplied by the local browser."""

    model_id: str
    room_id: str = "room-1"
    camera_index: int = 0
    camera_source: str = "native"
    camera_label: str = "Mac / USB camera"
    device: str = "auto"
    imgsz: int = 416
    confidence: float = 0.35
    iou: float = 0.70
    max_det: int = 100
    initial_occupancy: int = 0
    ignore_regions: tuple[tuple[float, float, float, float], ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any], model_ids: set[str]) -> "DashboardSettings":
        """Create settings from JSON and reject unsafe or unusable values."""

        if payload.get("enable_crossing_events") or payload.get("show_crossing_line"):
            raise ValueError("Camera crossing diagnostics were removed. Refresh OccupAI.")
        for field in ("camera_index", "imgsz", "max_det", "initial_occupancy"):
            if field in payload and type(payload[field]) is not int:
                raise ValueError(f"{field} must be an integer.")
        try:
            settings = cls(
                model_id=str(payload["model_id"]),
                room_id=str(payload.get("room_id", "room-1")),
                camera_index=int(payload.get("camera_index", 0)),
                camera_source=str(payload.get("camera_source", "native")),
                camera_label=str(payload.get("camera_label", "Mac / USB camera"))[:160],
                device=str(payload.get("device", "auto")),
                imgsz=int(payload.get("imgsz", 416)),
                confidence=float(payload.get("confidence", 0.35)),
                iou=float(payload.get("iou", 0.70)),
                max_det=int(payload.get("max_det", 100)),
                initial_occupancy=int(payload.get("initial_occupancy", 0)),
                ignore_regions=validate_regions(payload.get("ignore_regions", [])),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("The dashboard settings are incomplete or invalid.") from exc
        if settings.model_id not in model_ids:
            raise ValueError("Select a model listed by OccupAI.")
        if not settings.room_id.strip() or len(settings.room_id) > 128:
            raise ValueError("Select a valid room identity.")
        if not 0 <= settings.camera_index <= 9:
            raise ValueError("Camera index must be between 0 and 9.")
        if settings.camera_source not in {"native", "browser"}:
            raise ValueError("Camera source must be native or browser.")
        if settings.device not in {"auto", "cpu", "mps"}:
            raise ValueError("Device must be auto, cpu, or mps.")
        if not 320 <= settings.imgsz <= 1280 or settings.imgsz % 32:
            raise ValueError("Image size must be a multiple of 32 between 320 and 1280.")
        if not 0.05 <= settings.confidence <= 0.95:
            raise ValueError("Confidence must be between 0.05 and 0.95.")
        if not 0.1 <= settings.iou <= 0.95:
            raise ValueError("IoU must be between 0.10 and 0.95.")
        if not 1 <= settings.max_det <= 500:
            raise ValueError("Maximum detections must be between 1 and 500.")
        if settings.initial_occupancy != 0:
            raise ValueError("Project V3 derives occupancy from the room camera; starting occupancy must be zero.")
        return settings


def discover_models(project_root: Path) -> list[ModelOption]:
    """Find local PyTorch checkpoints without allowing arbitrary browser paths."""

    project_root = project_root.resolve()
    candidates: set[Path] = set()
    baseline = project_root / "yolov8n.pt"
    if baseline.is_file():
        candidates.add(baseline)
    for pattern in ("models/**/*.pt", "runs/**/weights/*.pt", "exports/**/*.pt"):
        candidates.update(path for path in project_root.glob(pattern) if path.is_file()
                          and not path.is_relative_to(project_root / 'models/trained_camera')
                          and not path.is_relative_to(project_root / 'models/piropo_transformer_count')
                          and not path.is_relative_to(project_root / 'runs/person'))

    options: list[ModelOption] = []
    for path in sorted(candidates, key=lambda item: str(item).casefold()):
        relative = path.relative_to(project_root)
        is_yolo11 = relative == Path("models/camera_baselines/yolo11s.pt")
        is_rtdetr = relative == Path("models/camera_baselines/rtdetr-l.pt")
        if is_yolo11:
            label = "YOLO11s"
        elif is_rtdetr:
            label = "RT-DETR-L"
        elif relative == Path("yolov8n.pt"):
            label = "YOLOv8n"
        elif path.name == "best.pt":
            if relative == Path("models/piropo_transformer_count/best.pt"):
                label = "PIROPO whole-frame room counter"
            else:
                label = f"{_room_model_name(path)} · room model"
        elif path.name == "last.pt":
            label = f"{_room_model_name(path)} · latest"
        else:
            version = re.fullmatch(r"epoch(\d+)", path.stem)
            label = (f"{_room_model_name(path)} · epoch {version[1]}" if version
                     else f"{_room_model_name(path)} · {path.stem.replace('_', ' ')}")
        is_transformer = relative == Path("models/piropo_transformer_count/best.pt")
        options.append(
            ModelOption(
                id="model-" + hashlib.sha256(relative.as_posix().encode()).hexdigest()[:20],
                label=label,
                path=str(path),
                size_mb=round(path.stat().st_size / (1024 * 1024), 1),
                kind="transformer_count" if is_transformer else "rtdetr" if is_rtdetr else "detector",
                experimental=is_transformer,
                default_confidence=0.20 if is_yolo11 else 0.40 if is_rtdetr else 0.35,
                default_imgsz=640 if is_yolo11 or is_rtdetr else 416,
                default_iou=0.60 if is_yolo11 else 0.70,
                preferred=is_yolo11 or (path == baseline and not
                    (project_root / "models/camera_baselines/yolo11s.pt").is_file()),
                provenance="pretrained" if is_yolo11 or is_rtdetr or path == baseline else "local checkpoint",
            )
        )
    from occupancy_counter.vision.trained_camera import packaged_models, MODELS
    for entry, path in packaged_models(project_root):
        name = entry['model']
        options.append(ModelOption(
            id='trained-'+name, label=MODELS[name]+' · trained', path=str(path),
            size_mb=round(path.stat().st_size/(1024*1024),1),
            kind='trained_yolo' if name.startswith('yolo') else 'onnx_detector',
            experimental=True, default_confidence=entry['confidence'],
            default_imgsz=entry['imgsz'], default_iou=.7, preferred=False,
            provenance=f"Calibration-selected trained checkpoint, epoch {entry['epoch']}",
        ))
    native = project_root / 'native_runtime'
    try:
        admission = json.loads((native / 'benchmark/admission.json').read_text())
        native_model = native / 'artifacts/rtdetr-l.onnx'
        if (admission.get('optional_runtime_passed') is True and native_model.is_file()
                and (native / 'build/liboccupai_rtdetr.dylib').is_file()):
            options.append(ModelOption(
                id='rtdetr-l-native-coreml-640', label='RT-DETR-L · Native',
                path=str(native_model), size_mb=round(native_model.stat().st_size / (1024 * 1024), 1),
                kind='native_rtdetr', experimental=True, default_confidence=.4,
                default_imgsz=640, default_iou=.7, preferred=False,
                provenance='Original pretrained RT-DETR-L exported to ONNX; C++ ONNX Runtime/Core ML',
            ))
    except (OSError, ValueError):
        pass
    return options


def _room_model_name(path: Path) -> str:
    """Keep checkpoint paths and training jargon out of the model picker."""
    run = path.parent.parent.name
    if run == "person_public_yolov8n_exploratory":
        return "YOLOv8n"
    return run.replace("_", " ").replace("-", " ")


def detector_device(requested: str) -> str:
    """Use the available Apple GPU for Auto, preserving explicit device choices."""
    if requested != "auto":
        return requested
    import torch

    return "mps" if torch.backends.mps.is_available() else "cpu"


class TablePulseEngine:
    """Own the room camera, detector, stabilised visible-person count."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame_jpeg: bytes | None = None
        self._settings: DashboardSettings | None = None
        self._room_counter = StableRoomCounter(window_size=5)
        self._status = "idle"
        self._error: str | None = None
        self._visible_people = 0
        self._visible_tables: int | None = None
        self._visible_chairs: int | None = None
        self._occupancy = 0
        self._fps = 0.0
        self._inference_ms = 0.0
        self._frame_index = 0
        self._last_frame_at: float | None = None
        self._started_at: str | None = None
        self._model_label: str | None = None
        self._model_kind: str | None = None
        self._model_experimental = False
        self._model_identity = None
        self._collection_observation = None
        self._raw_model_count: float | None = None
        self._browser_frame: bytes | None = None
        self._frame_available = threading.Event()
        self._frame_token: str | None = None

    def models(self) -> list[ModelOption]:
        return discover_models(self.project_root)

    def start(self, settings: DashboardSettings) -> str | None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("A camera test is already running.")
            models = {option.id: option for option in self.models()}
            option = models.get(settings.model_id)
            if option is None:
                raise ValueError("The selected model is no longer available.")
            if option.kind == 'native_rtdetr':
                if settings.imgsz != 640:
                    raise ValueError('RT-DETR-L Native requires image size 640.')
                if settings.device not in ('auto', 'cpu'):
                    raise ValueError('Select Auto for native Core ML acceleration, or CPU for the native CPU runtime.')
            if option.kind == 'onnx_detector':
                if settings.imgsz != option.default_imgsz:
                    raise ValueError(f'{option.label} requires image size {option.default_imgsz}.')
                if settings.device not in ('auto', 'cpu'):
                    raise ValueError('Choose Auto or CPU for this camera model.')
            if settings.ignore_regions and option.kind == "transformer_count":
                raise ValueError("Photograph areas require a detector with person boxes.")
            model_digest = hashlib.sha256()
            model_path = Path(option.path)
            try:
                with model_path.open('rb') as model_file:
                    for block in iter(lambda: model_file.read(1024 * 1024), b''):
                        model_digest.update(block)
                self._model_identity = {'sha256': model_digest.hexdigest(), 'file_name': model_path.name,
                                        'bytes': model_path.stat().st_size, 'kind': option.kind}
            except OSError as exc:
                raise ValueError('The selected model could not be read. Refresh the local model list.') from exc
            self._settings = settings
            self._room_counter.reset()
            self._stop_event.clear()
            self._frame_jpeg = None
            self._browser_frame = None
            self._frame_available.clear()
            self._frame_token = (
                secrets.token_urlsafe(24) if settings.camera_source == "browser" else None
            )
            self._status = "starting"
            self._error = None
            self._visible_people = 0
            self._occupancy = 0
            self._fps = 0.0
            self._inference_ms = 0.0
            self._frame_index = 0
            self._collection_observation = None
            self._last_frame_at = None
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._model_label = option.label
            self._model_kind = option.kind
            self._model_experimental = option.experimental
            self._visible_tables = None
            self._visible_chairs = None
            self._raw_model_count = None
            self._thread = threading.Thread(
                target=self._run,
                args=(option, settings),
                name="tablepulse-camera",
                daemon=True,
            )
            self._thread.start()
            return self._frame_token

    def submit_browser_frame(self, payload: bytes, token: str) -> None:
        """Keep only the newest frame from the browser that started this session."""
        from PIL import Image, UnidentifiedImageError

        with self._lock:
            self._check_frame_session(token)
        if not payload or len(payload) > 2 * 1024 * 1024:
            raise ValueError("Camera frames must be JPEG images smaller than 2 MB.")
        try:
            with Image.open(io.BytesIO(payload)) as frame:
                if frame.format != "JPEG" or max(frame.size) > 1920 or min(frame.size) < 1:
                    raise ValueError("Camera frames must be JPEG images up to 1920 pixels.")
                frame.verify()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("The camera frame is not a valid JPEG image.") from exc
        with self._lock:
            self._check_frame_session(token)
            self._browser_frame = payload
            self._frame_available.set()

    def _check_frame_session(self, token: str) -> None:
        if (
            self._frame_token is None
            or not secrets.compare_digest(self._frame_token, token)
            or self._stop_event.is_set()
            or self._status not in {"starting", "running"}
        ):
            raise ValueError("This camera session has ended. Start a new test to reconnect.")

    def _next_browser_frame(self) -> bytes | None:
        deadline = time.monotonic() + 15.0
        while not self._stop_event.is_set():
            self._frame_available.wait(timeout=0.25)
            with self._lock:
                frame = self._browser_frame
                self._browser_frame = None
                self._frame_available.clear()
            if frame is not None:
                return frame
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Camera frames stopped arriving. Keep this browser tab visible, check "
                    "your iPhone connection, then start a new test."
                )
        return None

    def stop(self, frame_token: str | None = None) -> None:
        with self._lock:
            if frame_token is not None:
                self._check_frame_session(frame_token)
            thread = self._thread
            self._stop_event.set()
            self._frame_available.set()
            self._frame_token = None
            if thread is not None and thread.is_alive():
                self._status = "stopping"
        if thread is not None and thread.is_alive():
            thread.join(timeout=4.0)
        with self._lock:
            if thread is not None and thread.is_alive():
                self._status = "stopping"
            elif self._status not in {"error", "idle"}:
                self._status = "stopped"
            self._frame_jpeg = None

    def record_room_detections(self, visible_people: int) -> int:
        """Record one raw detector result and return the stable live room count."""

        with self._lock:
            self._visible_people = visible_people
            self._occupancy = self._room_counter.update(visible_people)
            return self._occupancy

    def frame(self) -> bytes | None:
        with self._lock:
            return self._frame_jpeg

    def set_ignore_regions(self, regions, session: str) -> None:
        regions = validate_regions(regions)
        with self._lock:
            if session != self._started_at or self._status != "running" or self._settings is None:
                raise ValueError("The camera session changed. Start the camera and mark the areas again.")
            if self._model_kind == "transformer_count":
                raise ValueError("Photograph areas require a detector with person boxes.")
            self._settings = replace(self._settings, ignore_regions=regions)
            self._room_counter.reset()
            self._occupancy = 0
            self._visible_people = 0
            self._last_frame_at = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "error": self._error,
                "visible_people": self._visible_people,
                "visible_tables": self._visible_tables,
                "visible_chairs": self._visible_chairs,
                "available_seats": None,
                "seat_status": "unverified",
                "occupancy": self._occupancy,
                "occupancy_source": "room_camera",
                "smoothing_window_frames": self._room_counter.window_size,
                "fps": round(self._fps, 1),
                "inference_ms": round(self._inference_ms, 1),
                "frame_index": self._frame_index,
                "frame_age_seconds": round(time.monotonic() - self._last_frame_at, 2) if self._last_frame_at is not None else None,
                "started_at": self._started_at,
                "model_label": self._model_label,
                "model_kind": self._model_kind,
                "model_experimental": self._model_experimental,
                "model_identity": self._model_identity,
                "collection_observation": self._collection_observation,
                "raw_model_count": self._raw_model_count,
                "settings": asdict(self._settings) if self._settings else None,
            }

    def _run(self, option: ModelOption, settings: DashboardSettings) -> None:
        capture = None
        model = None
        try:
            import cv2

            if option.kind == "transformer_count":
                from occupancy_counter.vision.transformer_count import TransformerPeopleCounter

                model = TransformerPeopleCounter(option.path, device=settings.device)
            else:
                if option.kind in ('trained_yolo', 'onnx_detector'):
                    from occupancy_counter.vision.trained_camera import load_trained_camera
                    model = load_trained_camera(self.project_root, option, settings.device)
                elif option.kind == 'native_rtdetr':
                    from occupancy_counter.vision.native_rtdetr import load_native_rtdetr
                    model = load_native_rtdetr(self.project_root, settings.device)
                else:
                    from ultralytics import RTDETR, YOLO
                    model = RTDETR(option.path) if option.kind == "rtdetr" else YOLO(option.path)
                inference_device = 'cpu' if option.kind == 'onnx_detector' else detector_device(settings.device)
                from occupancy_counter.vision.restaurant_objects import restaurant_classes, object_counts
                categories = restaurant_classes(model.names)
            if self._stop_event.is_set():
                return
            if settings.camera_source == "native":
                capture = cv2.VideoCapture(settings.camera_index)
                capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
                if not capture.isOpened():
                    raise RuntimeError(
                        "The camera could not be opened. Check macOS Camera permission for "
                        "Terminal or Python and close other apps using the camera."
                    )

            recent_times: deque[float] = deque(maxlen=24)
            while not self._stop_event.is_set():
                if settings.camera_source == "browser":
                    import numpy as np

                    payload = self._next_browser_frame()
                    if payload is None:
                        break
                    frame = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        raise RuntimeError("The browser camera frame could not be decoded.")
                else:
                    ok, frame = capture.read()
                    if not ok:
                        raise RuntimeError("The camera disconnected or stopped returning frames.")
                frame_observed_at = time.time()
                frame_started = time.perf_counter()
                if option.kind == "transformer_count":
                    prediction = model.predict(frame)
                    visible_people = prediction.count
                    inference_ms = prediction.inference_ms
                    annotated = frame.copy()
                    with self._lock:
                        self._raw_model_count = prediction.raw_count
                        self._visible_tables = None
                        self._visible_chairs = None
                else:
                    prediction_args: dict[str, Any] = {
                        "source": frame,
                        "imgsz": settings.imgsz,
                        "conf": settings.confidence,
                        "iou": settings.iou,
                        "max_det": settings.max_det,
                        "classes": list(categories.values()),
                        "verbose": False,
                    }
                    prediction_args["device"] = inference_device
                    if option.kind == 'trained_yolo':
                        prediction_args['rect'] = False
                    result = model.predict(**prediction_args)[0]
                    all_boxes = result.boxes
                    with self._lock:
                        regions = self._settings.ignore_regions if self._settings else ()
                    if regions and all_boxes is not None and len(all_boxes):
                        import torch
                        labels = all_boxes.cls.detach().cpu().tolist()
                        positions = all_boxes.xyxyn.detach().cpu().tolist()
                        keep = [label != categories["person"] or not person_is_ignored(box, regions)
                                for label, box in zip(labels, positions, strict=True)]
                        result.boxes = all_boxes[torch.tensor(keep, device=all_boxes.data.device, dtype=torch.bool)]
                        all_boxes = result.boxes
                    counts = object_counts(all_boxes.cls.detach().cpu().tolist() if all_boxes is not None else [], categories)
                    visible_people = int(counts["person"])
                    with self._lock:
                        self._visible_tables = counts["table"]
                        self._visible_chairs = counts["chair"]
                    speed = getattr(result, "speed", {}) or {}
                    inference_ms = float(speed.get("inference", 0.0) or 0.0)
                    annotated = result.plot(labels=True, conf=False, line_width=2)

                stable_people = self.record_room_detections(visible_people)
                observation_settings = asdict(settings)
                observation_settings['ignore_regions'] = regions if option.kind != 'transformer_count' else ()

                cv2.putText(
                    annotated,
                    f"People in room: {self._occupancy}",
                    (24, 42),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.9,
                    (74, 235, 200),
                    2,
                    cv2.LINE_AA,
                )
                if option.kind == "transformer_count":
                    cv2.putText(
                        annotated,
                        "Whole-frame counter (no boxes)",
                        (24, 72),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.55,
                        (255, 255, 255),
                        1,
                        cv2.LINE_AA,
                    )
                ok, encoded = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 86])
                if not ok:
                    raise RuntimeError("The annotated camera frame could not be encoded.")

                now = time.perf_counter()
                recent_times.append(now)
                fps = 0.0
                if len(recent_times) > 1:
                    fps = (len(recent_times) - 1) / (recent_times[-1] - recent_times[0])
                with self._lock:
                    if self._stop_event.is_set():
                        break
                    self._status = "running"
                    self._frame_jpeg = encoded.tobytes()
                    self._inference_ms = inference_ms or (now - frame_started) * 1000
                    self._fps = fps
                    self._frame_index += 1
                    self._last_frame_at = time.monotonic()
                    self._collection_observation = {
                        'frame_index': self._frame_index, 'observed_at_unix': frame_observed_at,
                        'available_at_unix': time.time(), 'occupancy': stable_people,
                        'settings': observation_settings, 'started_at': self._started_at,
                        'frame_geometry': {'width': int(frame.shape[1]), 'height': int(frame.shape[0])},
                        'timestamp_basis': 'laptop_decoded_frame' if settings.camera_source == 'browser' else 'laptop_camera_read',
                    }
        except Exception as exc:  # Surface camera/model failures in the local UI.
            with self._lock:
                self._status = "error"
                self._error = str(exc)
        finally:
            if option.kind == 'native_rtdetr' and model is not None:
                model.close()
            if capture is not None:
                capture.release()
            with self._lock:
                self._frame_token = None
                self._browser_frame = None
                self._frame_jpeg = None
                self._fps = 0.0
                if self._status != "error":
                    self._status = "stopped"


class TablePulseHandler(BaseHTTPRequestHandler):
    """Serve the dashboard, JSON controls and MJPEG stream."""

    engine: TablePulseEngine
    project_root: Path
    static_root: Path

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def _trusted_request(self, mutation=False) -> bool:
        """Reject rebinding hosts and browser requests from unrelated origins."""
        host = self.headers.get("Host", "")
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        bound = self.server.server_address[0]
        if bound not in {"0.0.0.0", "::"}:
            allowed.add(f"{bound}:{port}")
        trusted_host = host.lower() in allowed
        if not trusted_host and bound in {"0.0.0.0", "::"}:
            try:
                parsed = urlparse("http://" + host)
                ipaddress.ip_address(parsed.hostname)
                trusted_host = parsed.port == port and parsed.netloc == host and not parsed.username
            except (ValueError, TypeError):
                pass
        if not trusted_host:
            self._send_json({"error": "Open OccupAI using its local workspace address."}, HTTPStatus.FORBIDDEN)
            return False
        origin = self.headers.get("Origin")
        if mutation and origin and origin != f"http://{host}":
            self._send_json({"error": "Open controls from the OccupAI workspace."}, HTTPStatus.FORBIDDEN)
            return False
        if mutation and self.headers.get("Sec-Fetch-Site") == "cross-site":
            self._send_json({"error": "Cross-site control requests are not allowed."}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def log_message(self, format_string: str, *args: Any) -> None:
        if not getattr(self, "path", "").startswith(("/api/status", "/api/frame", "/api/analytics", "/api/sensors", "/api/doorways", "/api/sensor-mode", "/zones/api/")):
            super().log_message(format_string, *args)

    def _send_bytes(self, payload: bytes, content_type: str, status: int = 200, headers=None, *, allow_workspace_frame=False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        ancestors = "'self'" if allow_workspace_frame else "'none'"
        self.send_header("Content-Security-Policy", f"default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, payload: Any, status: int = 200, headers=None) -> None:
        self._send_bytes(
            (json.dumps(payload) + "\n").encode("utf-8"),
            "application/json; charset=utf-8",
            status,
            headers,
        )

    def _session_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            value = cookie.get(f"{COOKIE_NAME}_{self.server.server_port}")
            return value.value if value else ""
        except CookieError:
            return ""

    def _session_cookie(self, token):
        # Login is loopback-only HTTP. LAN authentication requires local HTTPS first.
        name = f"{COOKIE_NAME}_{self.server.server_port}"
        return f"{name}={token}; Path=/; HttpOnly; SameSite=Strict" + ("; Max-Age=0" if not token else "")

    def _require_session(self):
        if self.server.access.session(self._session_token()):
            return True
        self._send_json({"error": "Sign in to your OccupAI workspace.", "login_required": True}, HTTPStatus.UNAUTHORIZED)
        return False

    def _operator_name(self):
        session = self.server.access.session(self._session_token())
        if session is None:
            raise AccessError('Sign in to your OccupAI workspace.', HTTPStatus.UNAUTHORIZED)
        return session['username']

    def _auth_request(self, path):
        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
            self._send_json({"error": "Sign in on the laptop hosting OccupAI."}, HTTPStatus.FORBIDDEN)
            return
        try:
            payload = self._read_json()
            if path == "/api/auth/setup":
                if payload.get("password") != payload.get("password_confirm"):
                    raise AccessError("The passwords do not match.")
                token = self.server.access.create_account(payload.get("username"), payload.get("password"))
            elif path == "/api/auth/login":
                token = self.server.access.login(payload.get("username"), payload.get("password"))
            else:
                if not self._require_session():
                    return
                self.server.access.logout(self._session_token())
                token = ""
            self._send_json({"ok": True}, headers={"Set-Cookie": self._session_cookie(token)})
        except AccessError as exc:
            self._send_json({"error": str(exc)}, exc.status)
        except OSError:
            self._send_json({"error": "Workspace account storage is unavailable. Check local access."}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _read_json(self) -> dict[str, Any]:
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Use the application/json content type.")
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Chunked requests are not supported.")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Invalid request length.") from exc
        if size <= 0 or size > 64 * 1024:
            raise ValueError("Request body must contain a small JSON object.")
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete body")
            payload = json.loads(raw)
            json.dumps(payload, allow_nan=False)
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Request body must contain valid finite JSON.") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request JSON must be an object.")
        return payload

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if not self._trusted_request():
            return
        path = urlparse(self.path).path
        if path in {"/login", "/about"}:
            if path == "/login" and not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Sign in on the laptop hosting OccupAI."}, HTTPStatus.FORBIDDEN)
                return
            if path == "/login" and self.server.access.session(self._session_token()):
                self._send_bytes(b"", "text/plain", HTTPStatus.SEE_OTHER, {"Location": "/"})
            else:
                self._serve_static("login.html" if path == "/login" else "about.html")
            return
        if path.startswith("/static/") and path in {"/static/app.css", "/static/app.js", "/static/workspace.js", "/static/restaurant_benchmark.js", "/static/simulation_forecast.js", "/static/pages.css", "/static/access.js", "/static/session.js", "/static/planning.js", "/static/count_review.js", "/static/planning.css", "/static/zones.css", "/static/zones.js"}:
            self._serve_static(path.removeprefix("/static/"))
            return
        if path == "/api/auth/session":
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Sign in on this laptop."}, HTTPStatus.FORBIDDEN)
                return
            try:
                self._send_json(self.server.access.status(self._session_token()))
            except OSError:
                self._send_json({"error": "Workspace account storage is unavailable."}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        if path in {"/", "/planning", "/zones", "/zones/"} and not self.server.access.session(self._session_token()):
            self._send_bytes(b"", "text/plain", HTTPStatus.SEE_OTHER, {"Location": "/login"})
            return
        if not self._require_session():
            return
        if path == "/":
            self._serve_static("index.html")
        elif path == '/zones' or path.startswith('/zones/'):
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({'error': 'Live zones are available on this laptop only.'}, HTTPStatus.FORBIDDEN)
                return
            if path in {'/zones', '/zones/'}:
                self._serve_static('zones.html')
            else:
                self._relay_zones(path)
        elif path == "/planning":
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Planning is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            self._serve_static("planning.html")
        elif path == "/api/planning":
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Planning is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            try:
                params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                allowed = {'room', 'source', 'regime', 'target', 'start', 'coverage_start', 'as_of'}
                if set(params) - allowed or any(len(v) != 1 for v in params.values()):
                    raise ValueError('Use one value per documented planning filter.')
                self._send_json(self.server.planning_workspace.report(count_source_defaults({k: v[0] for k, v in params.items()})))
            except (ValueError, TypeError, OverflowError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error, OSError):
                self._send_json({"error": "Planning storage is unavailable. Saved records are retained."}, HTTPStatus.SERVICE_UNAVAILABLE)
        elif path in ('/api/review-status','/api/review-issues'):
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({'error':'Sensor review is local only.'},HTTPStatus.FORBIDDEN);return
            try:
                params=parse_qs(urlparse(self.path).query,keep_blank_values=True)
                allowed={'room','days','include_cleared','regime'} if path.endswith('review-issues') else {'room'}
                if set(params)-allowed or any(len(v)!=1 for v in params.values()):raise ValueError('Use one value per review filter.')
                args={k:v[0] for k,v in params.items()}
                if 'days' in args:args['days']=int(args['days'])
                if 'include_cleared' in args:
                    if args['include_cleared'] not in ('0','1'):raise ValueError('Include archived flags must be 0 or 1.')
                    args['include_cleared']=args['include_cleared']=='1'
                self._send_json(self.server.planning_workspace.review_report(args) if path.endswith('review-issues')
                                else self.server.automatic_review.status(**args))
            except (ValueError,TypeError,OverflowError) as exc:self._send_json({'error':str(exc)},HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error,OSError):self._send_json({'error':'Sensor review status is unavailable.'},HTTPStatus.SERVICE_UNAVAILABLE)
        elif path in ('/api/count-checks','/api/count-period'):
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({'error':'Count review is available on this laptop only.'},HTTPStatus.FORBIDDEN)
                return
            try:
                params=parse_qs(urlparse(self.path).query,keep_blank_values=True)
                allowed={'room','source','regime','at'} if path.endswith('count-checks') else {'room','source','regime','start','end'}
                if set(params)-allowed or any(len(v)!=1 for v in params.values()):raise ValueError('Use one value per count-review filter.')
                method='overview' if path.endswith('count-checks') else 'review_context'
                self._send_json(self.server.planning_workspace.count_report(method,{k:v[0] for k,v in params.items()}))
            except (ValueError,TypeError,OverflowError) as exc:
                self._send_json({'error':str(exc)},HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error,OSError):
                self._send_json({'error':'Recorded count review is unavailable. Saved history is retained.'},HTTPStatus.SERVICE_UNAVAILABLE)
        elif path == "/api/models":
            self._send_json({"models": [asdict(option) for option in self.engine.models()]})
        elif path == "/api/status":
            self._send_json(self.engine.snapshot())
        elif path == "/api/camera-snapshot":
            frame = self.engine.frame()
            if frame is None or self.engine.snapshot()["status"] != "running":
                self._send_json({"error": "Start the camera before marking photographs."}, HTTPStatus.CONFLICT)
            else:
                self._send_bytes(frame, "image/jpeg")
        elif path == "/api/sensors":
            # Sensor details stay on the laptop even if the camera server is bound to LAN.
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Sensor overview is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            from occupancy_counter.ui.sensors import sensor_snapshot
            snapshot = sensor_snapshot(self.project_root)
            snapshot['restart'] = self.server.sensor_restart.snapshot()
            self._send_json(snapshot)
        elif path == "/api/stream":
            self._stream_frames()
        elif path == "/api/analytics":
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Analytics is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            try:
                params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                self._send_json(self.server.analytics.report(
                    room=params.get("room", ["room-1"])[0], hours=int(params.get("hours", ["24"])[0]),
                    algorithm=params.get("algorithm", ["last_value"])[0], source=params.get("source", ["sensor"])[0]))
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error, OSError):
                self._send_json({"error": "Analytics history is unavailable. Check local storage."}, HTTPStatus.SERVICE_UNAVAILABLE)
        elif path == '/api/forecast-evaluation/export':
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({'error': 'Forecast scoring is available on this laptop only.'}, HTTPStatus.FORBIDDEN)
                return
            try:
                params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                if set(params)-{'room','algorithm','hours'} or any(len(v)!=1 for v in params.values()):
                    raise ValueError('Use one value per forecast scoring filter.')
                data = self.server.analytics.download_evaluation(
                    params.get('room',['room-1'])[0], params.get('algorithm',['last_value'])[0],
                    int(params.get('hours',['24'])[0]))
                self._send_bytes(data, 'text/csv; charset=utf-8', headers={
                    'Content-Disposition': 'attachment; filename="sensor-forecast-scores.csv"'})
            except (ValueError, TypeError) as exc:
                self._send_json({'error': str(exc)}, HTTPStatus.BAD_REQUEST)
            except (OSError, sqlite3.Error):
                self._send_json({'error': 'Forecast scores are unavailable. Saved predictions are retained.'}, HTTPStatus.SERVICE_UNAVAILABLE)
        elif path in {'/api/simulation-forecast', '/api/occupancy-sarimax'}:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({'error': 'Experimental forecasts are available on this laptop only.'}, HTTPStatus.FORBIDDEN)
                return
            try:
                params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                if set(params)-{'room', 'anchor', 'days'} or any(len(v)!=1 for v in params.values()):
                    raise ValueError('Use one value per simulation filter.')
                anchor = params.get('anchor', ['0'])[0]
                if anchor not in ('0', '1'):
                    raise ValueError('Sensor anchor must be 0 or 1.')
                if path == '/api/occupancy-sarimax':
                    from occupancy_counter.forecasting.history_sarimax import report
                else:
                    from occupancy_counter.forecasting.simulation import report
                self._send_json(report(self.project_root, room=params.get('room', ['room-1'])[0],
                                       anchor=anchor=='1', days=int(params.get('days', ['7'])[0])))
            except (ValueError, TypeError, OverflowError) as exc:
                self._send_json({'error': str(exc)}, HTTPStatus.BAD_REQUEST)
            except (OSError, sqlite3.Error, KeyError):
                self._send_json({'error': 'The experimental SARIMAX model is unavailable.'}, HTTPStatus.SERVICE_UNAVAILABLE)
        elif path in {"/api/restaurant-benchmark", "/api/restaurant-benchmark/export"}:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Restaurant evaluation is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            from occupancy_counter.ui.restaurant_benchmark import report, export_csv
            try:
                if path.endswith('/export'):
                    self._send_bytes(export_csv(), 'text/csv; charset=utf-8', headers={
                        'Content-Disposition': 'attachment; filename="restaurant-actual-vs-predicted.csv"'})
                else:
                    self._send_json(report())
            except (OSError, ValueError):
                self._send_json({"error": "Historical restaurant evaluation is unavailable."}, HTTPStatus.SERVICE_UNAVAILABLE)
        elif path in {"/api/forecast-history", "/api/forecast-history/export"}:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send_json({"error": "Forecast history is available on this laptop only."}, HTTPStatus.FORBIDDEN)
                return
            try:
                params = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                room, source = params.get('room', ['room-1'])[0], params.get('source', ['sensor'])[0]
                if path.endswith('/export'):
                    self._send_bytes(self.server.analytics.download_history(room, source), 'application/zip')
                else:
                    self._send_json(self.server.analytics.collection_status(room, source))
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error, OSError):
                self._send_json({"error": "Forecast history is unavailable. Check local storage."}, HTTPStatus.SERVICE_UNAVAILABLE)
        else:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if not self._trusted_request(mutation=True):
            return
        path = urlparse(self.path).path
        try:
            if path in {"/api/auth/setup", "/api/auth/login", "/api/auth/logout"}:
                self._auth_request(path)
                return
            if not self._require_session():
                return
            if path.startswith('/zones/'):
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error': 'Live zone controls are local only.'}, HTTPStatus.FORBIDDEN)
                    return
                self._relay_zones(path, self._read_json())
                return
            if path in ('/api/review-issues/crossing', '/api/manual-crossing'):
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error':'Count correction is local only.'},HTTPStatus.FORBIDDEN)
                    return
                from occupancy_counter.ui.sensors import add_manual_crossing, confirm_reviewed_crossing
                from occupancy_counter.hardware.store import APIError
                try:
                    payload = self._read_json()
                    reviewer = self._operator_name()
                    result = (add_manual_crossing(self.project_root, payload, reviewer) if path == '/api/manual-crossing'
                              else confirm_reviewed_crossing(self.project_root, payload, self.server.automatic_review, reviewer))
                    self._send_json(result)
                except APIError as exc:
                    self._send_json({'error':str(exc)},exc.status)
                except (sqlite3.Error,OSError):
                    self._send_json({'error':'Correction outcome could not be confirmed. Retry the same flag and direction.'},HTTPStatus.SERVICE_UNAVAILABLE)
                return
            if path in ('/api/count-checks','/api/count-period','/api/review-issues','/api/review-issues/clear','/api/review-issues/bulk'):
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error':'Count review is local only.'},HTTPStatus.FORBIDDEN)
                    return
                try:
                    payload=self._read_json()
                    payload['reviewed_by']=self._operator_name()
                    self._send_json(self.server.planning_workspace.review_mutation(path,payload),HTTPStatus.CREATED)
                except (sqlite3.Error,OSError):
                    self._send_json({'error':'Count review could not be committed. Refresh before retrying.'},HTTPStatus.SERVICE_UNAVAILABLE)
                return
            if path in ('/api/planning/records', '/api/planning/issue'):
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({"error": "Planning changes are local only."}, HTTPStatus.FORBIDDEN)
                    return
                try:
                    payload = self._read_json()
                    if path.endswith('/records'):
                        records = payload.get('records')
                        if isinstance(records, list):
                            reviewer=self._operator_name()
                            normalized=[]
                            for record in records:
                                if isinstance(record,dict):
                                    record=count_source_defaults(record)
                                    if record.get('kind') in ('review','audit') and isinstance(record.get('data'),dict):
                                        record=dict(record,data=dict(record['data'],reviewed_by=reviewer))
                                normalized.append(record)
                            records=normalized
                        result = self.server.planning_workspace.import_records(records)
                    else:
                        result = self.server.planning_workspace.issue(count_source_defaults(payload))
                    self._send_json(result, HTTPStatus.CREATED)
                except (sqlite3.Error, OSError):
                    self._send_json({"error": "Planning storage is unavailable; the batch was not committed."}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            if path == '/api/room-reset':
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error': 'Room reset is available on this laptop only.'}, HTTPStatus.FORBIDDEN)
                    return
                from occupancy_counter.ui.sensors import reset_room
                from occupancy_counter.hardware.store import APIError
                try:
                    self._send_json(reset_room(self.project_root, self._read_json(),
                                              self.server.automatic_review, self.server.planning_workspace,
                                              self._operator_name()))
                except APIError as exc:
                    self._send_json({'error': str(exc)}, exc.status)
                return
            if path == '/api/starting-count':
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error': 'Starting count can be set on this laptop only.'}, HTTPStatus.FORBIDDEN)
                    return
                from occupancy_counter.ui.sensors import set_starting_count
                from occupancy_counter.hardware.store import APIError
                try:
                    self._send_json(set_starting_count(self.project_root, self._read_json()))
                except APIError as exc:
                    self._send_json({'error': str(exc)}, exc.status)
                return
            if path == '/api/sensor-restart':
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({'error': 'Sensor restart is available on this Mac only.'}, HTTPStatus.FORBIDDEN)
                    return
                from occupancy_counter.hardware.store import APIError
                try:
                    self._send_json(self.server.sensor_restart.request(self._read_json()), HTTPStatus.ACCEPTED)
                except APIError as exc:
                    self._send_json({'error': str(exc)}, exc.status)
                return
            if path in ("/api/doorways", "/api/sensor-mode"):
                if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                    self._send_json({"error": "Doorway setup is local only."}, HTTPStatus.FORBIDDEN)
                    return
                origin = self.headers.get("Origin")
                if origin and origin not in {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}:
                    self._send_json({"error": "Open doorway setup on this laptop."}, HTTPStatus.FORBIDDEN)
                    return
                from occupancy_counter.hardware.registry import register_doorway
                from occupancy_counter.hardware.store import APIError
                try:
                    if path == "/api/sensor-mode":
                        from occupancy_counter.ui.sensors import forward_sensor_mode
                        self._send_json(forward_sensor_mode(self._read_json(), self.headers.get("Authorization", "")))
                    else:
                        self._send_json(register_doorway(self.project_root, self._read_json(), self.headers.get("Authorization", "")), HTTPStatus.CREATED)
                except APIError as exc:
                    self._send_json({"error": str(exc)}, exc.status)
                return
            if path == "/api/frame":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2 * 1024 * 1024:
                    raise ValueError("Camera frames must be smaller than 2 MB.")
                if self.headers.get_content_type() != "image/jpeg":
                    raise ValueError("Camera frames must use the image/jpeg content type.")
                self.engine.submit_browser_frame(
                    self.rfile.read(size), self.headers.get("X-Camera-Token", "")
                )
                self._send_json({"ok": True})
                return
            payload = self._read_json()
            if path == "/api/start":
                model_ids = {option.id for option in self.engine.models()}
                settings = DashboardSettings.from_payload(payload, model_ids)
                token = self.engine.start(settings)
                self._send_json({"ok": True, "status": "starting", "frame_token": token})
            elif path == "/api/stop":
                self.engine.stop(payload.get("frame_token"))
                self._send_json({"ok": True, "status": self.engine.snapshot()["status"]})
            elif path == "/api/ignore-regions":
                self.engine.set_ignore_regions(payload.get("regions"), payload.get("session"))
                self._send_json({"ok": True})
            else:
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
        except TimeoutError:
            self._send_json({"error": "Request timed out."}, HTTPStatus.REQUEST_TIMEOUT)
        except AccessError as exc:
            self._send_json({'error':str(exc),'login_required':True},exc.status)
        except (RuntimeError, ValueError, TypeError, OverflowError) as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _relay_zones(self, path, payload=None):
        from occupancy_counter.ui.zone_viewer import GET_PATHS, POST_PATHS, relay, ViewerUnavailable
        if path not in (GET_PATHS if payload is None else POST_PATHS):
            self._send_json({'error': 'Unknown zone viewer endpoint.'}, HTTPStatus.NOT_FOUND)
            return
        try:
            status, body, kind = relay(path, payload, self.headers.get('X-Viewer-Token', ''))
            self._send_bytes(body, kind, status, allow_workspace_frame=(path == '/zones/view'))
        except ViewerUnavailable as exc:
            self._send_json({'error': str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _serve_static(self, name: str) -> None:
        file_path = self.static_root / name
        if not file_path.is_file():
            self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
            return
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        content=file_path.read_bytes()
        if name=='planning.html' and self.server.planning_workspace.defaults:
            import html
            config=dict(self.server.planning_workspace.defaults,snapshot_time=self.server.planning_workspace.snapshot)
            attribute=' data-planning-workspace="'+html.escape(json.dumps(config),quote=True)+'"'
            content=content.replace(b'<main id="planningMain"',b'<main id="planningMain"'+attribute.encode(),1)
        self._send_bytes(content, content_type)

    def _stream_frames(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last_frame: bytes | None = None
        session_token = self._session_token()
        try:
            while True:
                if not self.server.access.session(session_token):
                    return
                if self.engine.snapshot()["status"] not in {"starting", "running"}:
                    return
                frame = self.engine.frame()
                if frame is not None and frame is not last_frame:
                    self.wfile.write(b"--frame\r\n")
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode())
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                    last_frame = frame
                time.sleep(0.03)
        except (BrokenPipeError, ConnectionResetError):
            return


class DashboardServer(ThreadingHTTPServer):
    def serve_forever(self, poll_interval=0.5):
        self.analytics.start(self.RequestHandlerClass.engine)
        try:
            super().serve_forever(poll_interval)
        finally:
            self.analytics.stop()

    def server_close(self):
        if hasattr(self, "analytics"):
            self.analytics.stop()
        super().server_close()


def create_server(project_root: Path, host: str, port: int) -> ThreadingHTTPServer:
    """Create a localhost-only OccupAI server."""

    engine = TablePulseEngine(project_root)
    static_root = Path(__file__).with_name("static")
    handler = type(
        "ConfiguredTablePulseHandler",
        (TablePulseHandler,),
        {"engine": engine, "project_root": project_root, "static_root": static_root},
    )
    server = DashboardServer((host, port), handler)
    server.access = WorkspaceAccess(project_root)
    from occupancy_counter.hardware.restart import RestartController
    server.sensor_restart = RestartController(project_root)
    from occupancy_counter.ui.analytics import Analytics
    server.analytics = Analytics(project_root)
    from occupancy_counter.forecasting.planning import Planning
    server.planning = Planning(project_root, server.analytics.collection)
    from occupancy_counter.forecasting.assisted_review import AssistedReview
    server.count_review = AssistedReview(project_root,server.analytics,server.planning)
    from occupancy_counter.forecasting.automatic_review import AutomaticReview
    server.automatic_review = AutomaticReview(project_root,server.analytics,server.planning,server.count_review)
    server.analytics.automatic_review = server.automatic_review
    from occupancy_counter.forecasting.planning_workspace import PlanningWorkspace
    server.planning_workspace = PlanningWorkspace(server,project_root)
    server.daemon_threads = True
    return server
