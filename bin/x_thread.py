#!/usr/bin/env python3
"""Compatibility wrapper: x_thread now runs ThreadClipperX."""
import importlib.util
import os
import runpy
import sys

_target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "threadclipperx.py")
if __name__ == "__main__":
    sys.argv[0] = _target
    runpy.run_path(_target, run_name="__main__")
else:
    _mod = sys.modules.get("threadclipperx")
    if _mod is None:
        _spec = importlib.util.spec_from_file_location("threadclipperx", _target)
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules["threadclipperx"] = _mod
        _spec.loader.exec_module(_mod)
    sys.modules[__name__] = _mod
