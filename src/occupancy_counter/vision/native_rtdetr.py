"""Load the optional project-local C++ runtime without changing Python packages."""
import importlib.util
from pathlib import Path


def load_native_rtdetr(project_root: Path, device: str):
    if device not in ('auto', 'cpu'):
        raise ValueError('Select Auto for native Core ML acceleration, or CPU for the native CPU runtime.')
    path = project_root / 'native_runtime/runtime.py'
    spec = importlib.util.spec_from_file_location('occupai_native_runtime', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.NativeRTDETR('cpu' if device == 'cpu' else 'coreml')
