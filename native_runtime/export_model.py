"""Export the pinned existing pretrained checkpoint, without touching its source."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
sys.path.insert(0, str(ROOT / 'vendor/python'))
os.environ['YOLO_AUTOINSTALL'] = 'false'
os.environ['YOLO_OFFLINE'] = 'true'
os.environ['YOLO_CONFIG_DIR'] = str(ROOT / 'vendor/ultralytics_settings')
os.environ['MPLCONFIGDIR'] = str(ROOT / 'vendor/matplotlib')


def main():
    import torch
    import onnx
    import ultralytics
    from ultralytics import RTDETR
    source = PROJECT / 'models/camera_baselines/rtdetr-l.pt'
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert digest == '6de60b10d4bc566f00cda0f5b4d64afe4b66d48dc9695d2171effb7859d8e73f'
    target = ROOT / 'artifacts/rtdetr-l.pt'
    if not target.exists():
        shutil.copy2(source, target)
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    torch.set_grad_enabled(False)
    torch.set_num_threads(4)
    model = RTDETR(str(target))
    names = model.names
    exported = Path(model.export(format='onnx', imgsz=640, batch=1,
                                dynamic=False, simplify=False, opset=17,
                                nms=False, device='cpu', half=False))
    graph = onnx.load(exported)
    onnx.checker.check_model(graph)
    receipt = dict(source=str(source), source_sha256=digest,
                   onnx=str(exported), onnx_sha256=hashlib.sha256(exported.read_bytes()).hexdigest(),
                   input_size=640, batch=1, opset=17, precision='float32', nms=False,
                   names=names, ultralytics=ultralytics.__version__, torch=torch.__version__,
                   onnx_version=onnx.__version__, gradients=False,
                   inputs=[x.name for x in graph.graph.input], outputs=[x.name for x in graph.graph.output])
    (ROOT / 'artifacts/export_receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    print('EXPORT_VERIFIED', exported, flush=True)


if __name__ == '__main__':
    main()
