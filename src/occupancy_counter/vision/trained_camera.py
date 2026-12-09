"""Local, explicitly packaged camera checkpoints and transformer ONNX inference."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time

MODELS = {'yolo26n': 'YOLO26n', 'yolo26s': 'YOLO26s',
          'dfine_s': 'D-FINE-S', 'rfdetr_nano': 'RF-DETR Nano'}


def packaged_models(root):
    """Only expose admitted artifacts; raw state-only training files are not models."""
    root = Path(root).resolve()
    folder = root/'models/trained_camera'
    try:
        manifest = json.loads((folder/'manifest.json').read_text())
    except (OSError, ValueError):
        return []
    result = []
    for entry in manifest.get('models', []):
        name = entry.get('model')
        if name not in MODELS or entry.get('inference_verified') is not True:
            continue
        extension = '.pt' if name.startswith('yolo') else '.onnx'
        path = folder/(name+extension)
        if entry.get('file') != path.name or not path.is_file() or path.is_symlink():
            continue
        if path.stat().st_size != entry.get('bytes'):
            continue
        result.append((entry, path))
    return result


def load_trained_camera(root, option, device):
    root = Path(root).resolve()
    entry = next((e for e,p in packaged_models(root) if str(p) == option.path), None)
    if entry is None:
        raise ValueError('Refresh the camera model list; this checkpoint is unavailable.')
    path = Path(option.path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
        raise ValueError('The camera checkpoint checksum differs from its verified package.')
    if option.kind == 'trained_yolo':
        from ultralytics import YOLO
        return YOLO(str(path))
    return TransformerONNX(path, entry['model'], root)


class TransformerONNX:
    """Return the dashboard's standard Results/Boxes interface, without training deps."""
    names = {0: 'person', 1: 'dining table', 2: 'chair'}

    def __init__(self, path, model, root):
        try:
            import onnxruntime as ort
        except ImportError:
            # Reuse the project's existing bundled runtime on installations that
            # predate the ONNX inference requirement. Never fetch at camera start.
            vendor = root/'native_runtime/vendor/python'
            if not (vendor/'onnxruntime').is_dir():
                raise RuntimeError('Install requirements-inference.txt to use this camera model.') from None
            sys.path.insert(0, str(vendor))
            import onnxruntime as ort
        self.model = model
        self.size = 384 if model == 'rfdetr_nano' else 640
        self.class_ids = (1, 67, 62) if model == 'rfdetr_nano' else (0, 60, 56)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])

    def predict(self, source, imgsz=None, conf=.35, max_det=100, classes=None, device='cpu', **kwargs):
        import numpy as np
        import torch
        from PIL import Image
        from ultralytics.engine.results import Results

        if imgsz != self.size:
            raise ValueError(f'This camera model requires image size {self.size}.')
        if device not in ('cpu', 'auto'):
            raise ValueError('Choose Auto or CPU for this camera model.')
        started = time.perf_counter()
        # Match the frozen hosted preprocessing: RGB, square PIL bilinear resize;
        # D-FINE 0..1, RF-DETR ImageNet normalization. No letterbox or extra NMS.
        image = Image.fromarray(source[..., ::-1]).resize((self.size,self.size), Image.Resampling.BILINEAR)
        pixels = np.asarray(image, dtype=np.float32)/255.
        if self.model == 'rfdetr_nano':
            pixels = (pixels-np.array([.485,.456,.406],np.float32))/np.array([.229,.224,.225],np.float32)
        tensor = np.ascontiguousarray(pixels.transpose(2,0,1)[None])
        boxes, logits = self.session.run(['boxes','logits'], {'images':tensor})
        rows = decode_transformer(boxes[0], logits[0], self.class_ids, source.shape[:2], conf, max_det, classes)
        result = Results(source, path='', names=self.names, boxes=torch.from_numpy(rows))
        result.speed = {'inference': (time.perf_counter()-started)*1000}
        return [result]


def decode_transformer(boxes, logits, class_ids, shape, confidence, max_det, classes=None):
    """Global top-300 query/class selection followed by project class filtering."""
    import numpy as np
    if not np.isfinite(boxes).all() or not np.isfinite(logits).all():
        raise ValueError('The camera model returned non-finite detections.')
    probabilities = 1/(1+np.exp(-np.clip(logits, -80, 80)))
    # Stable ties agree with RF-DETR's official postprocessor.
    indices = np.argsort(-probabilities.ravel(), kind='stable')[:300]
    query, native_class = np.divmod(indices, logits.shape[-1])
    scores = probabilities.ravel()[indices]
    reverse = {native: project for project,native in enumerate(class_ids)}
    keep = [i for i,(c,s) in enumerate(zip(native_class,scores))
            if c in reverse and s >= confidence and (classes is None or reverse[c] in classes)][:max_det]
    if not keep:
        return np.empty((0,6), dtype=np.float32)
    picked = boxes[query[keep]]
    xyxy = np.concatenate((picked[:,:2]-picked[:,2:]/2, picked[:,:2]+picked[:,2:]/2), axis=1)
    h,w = shape
    scale = np.array([w,h,w,h],np.float32)
    xyxy = np.clip(xyxy*scale,0,scale)
    return np.column_stack((xyxy,scores[keep],[reverse[native_class[i]] for i in keep])).astype(np.float32)
