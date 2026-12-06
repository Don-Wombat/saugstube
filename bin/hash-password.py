#!/usr/bin/env python3
"""Create the value for SAUGSTUBE_PASSWORD_HASH (asks for the password without echoing it).

Usage: python3 bin/hash-password.py
   or: docker exec -it saugstube python -m saugstube.auth
"""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
runpy.run_module("saugstube.auth", run_name="__main__")
