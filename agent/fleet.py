#!/usr/bin/env python3
"""Launcher for the fleet-mesh CLI: `python fleet.py <command>`.

Exists so hooks and wrappers can run the package by file path, with no
PYTHONPATH or install step.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fleetmesh.cli import main  # noqa: E402

sys.exit(main())
