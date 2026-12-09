"""Fail closed before any project training outside Google's hosted Colab GPU."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path


def require_colab_cuda(device: str | int | None = None) -> None:
    """Local preparation/inference remain allowed; training has no local override.

    Colab's subprocesses inherit COLAB_RELEASE_TAG/COLAB_BACKEND_VERSION. Merely
    installing google-colab or having a CUDA GPU does not satisfy this policy.
    This is an execution guard against mistakes, not a tamper-proof attestation.
    """
    try:
        module_present = importlib.util.find_spec("google.colab") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        module_present = False
    hosted = bool(os.environ.get("COLAB_RELEASE_TAG") or os.environ.get("COLAB_BACKEND_VERSION"))
    if not module_present or not hosted or not Path("/content").is_dir():
        raise RuntimeError("Training is Google Colab-only. Open the notebook in a hosted Colab GPU runtime.")
    if device is not None and str(device) not in {"0", "cuda", "cuda:0", "auto"}:
        raise RuntimeError("Training must use the Colab CUDA GPU, never CPU or MPS.")
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError("Select Runtime > Change runtime type > GPU in Colab; CUDA is unavailable.")
