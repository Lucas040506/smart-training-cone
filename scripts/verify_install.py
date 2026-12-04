#!/usr/bin/env python3
"""Post-deployment self-check. Needs no radar and leaves the real data directory untouched.

Steps: environment -> native build -> automated tests -> start the service on a temporary
port and data directory -> check the main APIs and the web page -> stop. Exit code 0 means all passed.

    python3 scripts/verify_install.py            # full check
    python3 scripts/verify_install.py --quick    # skip the automated tests
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "rplidar_live"
results = []


def step(name, ok, detail=""):
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)
    return ok


def run(cmd, cwd, timeout=900):
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip().splitlines()[-3:]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port, path):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": f"127.0.0.1:{port}"})
    with urllib.request.urlopen(request, timeout=5) as response:
        body = response.read()
        return response.status, response.headers.get("Content-Type", ""), body


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--quick", action="store_true", help="skip the unit tests")
    args = parser.parse_args()

    step("Python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0])
    compiler = shutil.which("clang++")
    step("clang++ available", bool(compiler), compiler or "macOS: xcode-select --install; Linux: install clang")
    step("make available", bool(shutil.which("make")))
    if not all(results):
        return finish()

    ok, tail = run(["make"], APP)
    step("native capture binary builds (make)", ok and (APP / "bin/lidar_stream").exists(), " | ".join(tail) if not ok else "")

    if not args.quick:
        ok, tail = run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], APP)
        step("Python automated tests", ok, tail[-1] if tail else "")
        if shutil.which("node"):
            ok, tail = run(["node", "--test", "tests/training-core.test.cjs"], APP)
            step("front-end scoring tests (Node)", ok)
        else:
            print("[SKIP] front-end scoring tests: node not installed (only needed for tests, not at runtime)")

    port = free_port()
    with tempfile.TemporaryDirectory(prefix="stc-verify-") as data:
        imported, _ = run([sys.executable, str(ROOT / "scripts/import_sample_data.py"), "--destination", data], ROOT)
        step("sample data import", imported)
        server = subprocess.Popen([sys.executable, "server.py", "--port", str(port), "--recordings-dir", data],
                                  cwd=APP, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            up = False
            for _ in range(100):
                try:
                    get(port, "/api/state")
                    up = True
                    break
                except OSError:
                    if server.poll() is not None:
                        break
                    time.sleep(.2)
            step("service starts", up, f"http://127.0.0.1:{port}/" if up else (server.stdout.read() if server.poll() is not None else "timeout"))
            if up:
                status, kind, body = get(port, "/")
                step("web page", status == 200 and "text/html" in kind and "动作训练".encode() in body)
                for path in ("/training.js", "/annotate.js", "/profiles.js", "/overlay.js", "/profiles.css"):
                    status, _, _ = get(port, path)
                    step(f"static file {path}", status == 200)
                state = json.loads(get(port, "/api/state")[2])
                step("GET /api/state", "status" in state and "training" in state, state.get("status", ""))
                params = json.loads(get(port, "/api/params")[2])
                step("GET /api/params", len(params.get("schema", [])) >= 30, f"{len(params.get('schema', []))} params, {params.get('version')}")
                reports = json.loads(get(port, "/api/training-reports")[2])
                step("GET /api/training-reports", reports.get("total", 0) >= (3 if imported else 0), f"{reports.get('total')} reports")
                recordings = json.loads(get(port, "/api/recordings")[2])
                step("GET /api/recordings", len(recordings.get("items", [])) >= (4 if imported else 0))
                step("GET /api/athletes", "items" in json.loads(get(port, "/api/athletes")[2]))
        finally:
            server.terminate()
            try:
                server.wait(10)
            except subprocess.TimeoutExpired:
                server.kill()
    return finish()


def finish():
    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed" + ("" if all(results) else " - see FAIL items above"))
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.exit(main())
