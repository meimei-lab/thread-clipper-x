#!/usr/bin/env python3
"""Compatibility wrapper: x_thread now runs ThreadClipperX."""
import os
import runpy
import sys

if __name__ == "__main__":
    target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "threadclipperx.py")
    sys.argv[0] = target
    runpy.run_path(target, run_name="__main__")
else:
    _target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "threadclipperx.py")
    globals().update(runpy.run_path(_target, run_name="threadclipperx"))
