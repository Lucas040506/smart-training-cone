#!/usr/bin/env python3
"""Run idf.py from an activated ESP-IDF environment without machine-specific paths."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

root = Path(__file__).resolve().parent
idf_path = os.environ.get('IDF_PATH')
entry = Path(idf_path) / 'tools' / 'idf.py' if idf_path else None
if entry is None or not entry.is_file():
    found = shutil.which('idf.py')
    entry = Path(found) if found else None
if entry is None:
    raise SystemExit('请先激活 ESP-IDF 6.1 环境，使 IDF_PATH 或 idf.py 可用。')
python_env = os.environ.get('IDF_PYTHON_ENV_PATH')
python = Path(python_env) / 'bin' / 'python' if python_env else Path(sys.executable)
if not python.is_file():
    python = Path(sys.executable)
raise SystemExit(subprocess.call([str(python), str(entry), *sys.argv[1:]], cwd=root))
