"""Offline integration test. Run with a venv containing numpy and pyopencl."""
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
import subprocess
import sys
import tempfile
import threading
import time

prefix = bytes(range(76))
target = (1 << 246) - 1
address = "shb1" + "q" * 38
seen = set()


class Pool(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/work":
            assert data == dict(worker="testg0", address=address, mode="public")
            result = dict(job="test", prefix=prefix.hex(), share_target=f"{target:064x}", height=1)
        else:
            assert self.path == "/api/submit" and data["job"] == "test"
            nonce = data["nonce"]
            header = prefix + nonce.to_bytes(4, "little")
            valid = int.from_bytes(shbeebhash.pow_hash(header), "little") <= target
            assert valid
            seen.add(nonce)
            result = dict(ok=True)
        self.send_response(200)
        self.end_headers()
        try:
            self.wfile.write(json.dumps(result).encode())
        except (BrokenPipeError, ConnectionResetError):
            # Shutdown may interrupt an in-flight submission.
            if proc.poll() is None and not stats.exists():
                raise


with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Pool) as pool:
    subprocess.run(["tar", "-xzf", "dist/shbeeb-1.2.tar.gz", "-C", tmp], check=True)
    root = Path(tmp) / "shbeeb"
    sys.path.insert(0, str(root))
    import shbeebhash
    (root / "venv").symlink_to(sys.prefix)
    for filename in ("h-manifest.conf", "h-run.sh"):
        path = root / filename
        path.write_text(path.read_text().replace("/hive/miners/custom", tmp)
                        .replace("/var/log/miner", tmp).replace("/run/shbeeb", tmp + "/stats"))
    threading.Thread(target=pool.serve_forever, daemon=True).start()
    env = dict(os.environ, CUSTOM_TEMPLATE=address + ".test", CUSTOM_PASS="public",
               CUSTOM_URL=f"http://127.0.0.1:{pool.server_port}")
    for opt in ("--gpus 1,1", "--batch 5", "--address other", "--gpus 0"):
        result = subprocess.run(["bash", "-c", 'source "$1"', "hive", root / "h-config.sh"],
                                env=dict(env, CUSTOM_USER_CONFIG=opt))
        assert (result.returncode == 0) == (opt == "--gpus 0")
    proc = subprocess.Popen([root / "h-run.sh"])
    stats = Path(tmp) / "stats/gpu0.json"
    try:
        deadline = time.monotonic() + 90
        while not stats.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.25)
        data = json.loads(stats.read_text())
        assert data["hashrate"] > 0 and data["shares"] > 0 and seen
        print(data)
    finally:
        proc.terminate()
        proc.wait(timeout=12)
        pool.shutdown()
    assert proc.returncode == 0 and not stats.exists()
