"""Thin Python UI bridge to the native C++ inference library; no training."""
import ctypes as C
import hashlib
import json
from pathlib import Path
import threading
import time

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent


def preprocess(bgr):
    # Match RTDETRPredictor.pre_transform: stretch to a square, BGR -> RGB, /255.
    resized = cv2.resize(bgr, (640, 640), interpolation=cv2.INTER_LINEAR)
    return np.ascontiguousarray(resized[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255.0


def postprocess(raw, shape, confidence=.4, classes=(0, 56, 60), max_det=100):
    # Match RTDETRPredictor: strict > conf; top-k ordering; no NMS, no clipping.
    selected = raw[(raw[:, 4] > confidence) & np.isin(raw[:, 5], classes)][:max_det].copy()
    centre = selected[:, :2].copy()
    extent = selected[:, 2:4].copy() / 2
    selected[:, :2] = centre - extent
    selected[:, 2:4] = centre + extent
    selected[:, [0, 2]] *= shape[1]
    selected[:, [1, 3]] *= shape[0]
    return selected


class NativeRTDETR:
    def __init__(self, provider='coreml', *, compute_units='ALL', library_path=None, library_sha256=None):
        if provider not in ('coreml', 'cpu'):
            raise ValueError('Provider must be coreml or cpu')
        if compute_units not in ('ALL', 'CPUAndGPU'):
            raise ValueError('Compute units must be ALL or CPUAndGPU')
        receipt = json.loads((ROOT / 'artifacts/export_receipt.json').read_text())
        self.names = {int(k): v for k, v in receipt['names'].items()}
        model_path = ROOT / 'artifacts/rtdetr-l.onnx'
        if hashlib.sha256(model_path.read_bytes()).hexdigest() != receipt['onnx_sha256']:
            raise RuntimeError('Exported ONNX model no longer matches its verified receipt')
        selected_library = Path(library_path) if library_path is not None else ROOT / 'build/liboccupai_rtdetr.dylib'
        admission_path = ROOT / 'benchmark/admission.json'
        if library_path is not None:
            if not library_sha256 or hashlib.sha256(selected_library.read_bytes()).hexdigest() != library_sha256:
                raise RuntimeError('Comparison library requires its matching SHA256')
        elif admission_path.is_file():
            admission = json.loads(admission_path.read_text())
            if hashlib.sha256((ROOT / 'build/liboccupai_rtdetr.dylib').read_bytes()).hexdigest() != admission['library_sha256']:
                raise RuntimeError('Native library no longer matches its verified admission receipt')
        self.library = C.CDLL(str(selected_library))
        lib = self.library
        lib.occupai_error.restype = C.c_char_p
        lib.occupai_version.restype = C.c_char_p
        lib.occupai_create.argtypes = [C.c_char_p, C.c_int, C.c_char_p]
        lib.occupai_create.restype = C.c_void_p
        lib.occupai_destroy.argtypes = [C.c_void_p]
        lib.occupai_infer.argtypes = [C.c_void_p, C.POINTER(C.c_float), C.c_int64, C.POINTER(C.c_float), C.c_int64, C.POINTER(C.c_double)]
        lib.occupai_infer.restype = C.c_int
        cache = ROOT / ('artifacts/coreml_cache' if library_path is None and compute_units == 'ALL'
                       else 'artifacts/coreml_comparison_cache_' + compute_units)
        cache.mkdir(exist_ok=True)
        if library_path is not None or compute_units != 'ALL':
            if not hasattr(lib, 'occupai_create_with_units'):
                raise RuntimeError('This compute-unit comparison requires the separate build_gpu_comparison library')
            lib.occupai_create_with_units.argtypes = [C.c_char_p, C.c_int, C.c_char_p, C.c_char_p]
            lib.occupai_create_with_units.restype = C.c_void_p
            self.handle = lib.occupai_create_with_units(str(model_path).encode(), int(provider == 'coreml'), str(cache).encode(), compute_units.encode())
        else:
            self.handle = lib.occupai_create(str(model_path).encode(), int(provider == 'coreml'), str(cache).encode())
        if not self.handle:
            raise RuntimeError(lib.occupai_error().decode())
        self.lock = threading.Lock()
        self.provider = provider
        self.compute_units = compute_units

    def raw(self, tensor):
        if tensor.shape != (1, 3, 640, 640) or tensor.dtype != np.float32 or not tensor.flags.c_contiguous:
            raise ValueError('Expected contiguous float32 [1,3,640,640]')
        output = np.empty((300, 6), dtype=np.float32)
        elapsed = C.c_double()
        with self.lock:
            if not self.handle:
                raise RuntimeError('Native runtime is closed')
            rows = self.library.occupai_infer(self.handle, tensor.ctypes.data_as(C.POINTER(C.c_float)), tensor.size,
                                             output.ctypes.data_as(C.POINTER(C.c_float)), output.size, C.byref(elapsed))
            if rows < 0:
                raise RuntimeError(self.library.occupai_error().decode())
        return output[:rows], elapsed.value

    def predict(self, source, imgsz=640, conf=.4, classes=(0, 56, 60), max_det=100, **kwargs):
        if imgsz != 640:
            raise ValueError('This native export requires image size 640')
        from ultralytics.engine.results import Results
        import torch
        started = time.perf_counter()
        tensor = preprocess(source)
        preprocess_ms = (time.perf_counter() - started) * 1000
        raw, infer_ms = self.raw(tensor)
        started = time.perf_counter()
        boxes = postprocess(raw, source.shape, conf, classes, max_det)
        result = Results(source, path='local-frame', names=self.names, boxes=torch.from_numpy(boxes),
                         speed={'preprocess': preprocess_ms, 'inference': infer_ms,
                                'postprocess': (time.perf_counter() - started) * 1000})
        return [result]

    def close(self):
        with self.lock:
            if self.handle:
                self.library.occupai_destroy(self.handle)
                self.handle = None
