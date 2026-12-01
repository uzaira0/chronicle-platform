#!/usr/bin/env python3
"""Run a built-app probe against a loopback-only OpenSSL 3.5+ listener.

Pass the app test command as arguments (precede it with --android for ADB).
{port} is replaced with the reserved loopback port. Xcode tests receive the port
via the TEST_RUNNER_CHRONICLE_TLS_PROBE_PORT environment variable.
The listener exits after the first ClientHello and cannot receive HTTP data.
"""
from contextlib import ExitStack
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def main(command):
    android = command[:1] == ["--android"]
    if android:
        command = command[1:]
    if not command:
        sys.exit(__doc__)
    with ExitStack() as cleanup, tempfile.TemporaryDirectory(prefix="chronicle-tls-") as directory:
        trace = Path(directory) / "trace"
        with trace.open("w") as output:
            server = subprocess.Popen([
                os.environ.get("OPENSSL", "openssl"), "s_server", "-accept", "127.0.0.1:0",
                "-www", "-trace", "-tls1_3", "-nocert", "-naccept", "1",
            ], stdout=output, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 10
                while not (ready := re.search(r"^ACCEPT 127\.0\.0\.1:(\d+)$", trace.read_text(), re.M)):
                    if server.poll() is not None or time.monotonic() >= deadline:
                        sys.exit("OpenSSL listener failed to start: " + trace.read_text()[:500])
                    time.sleep(0.05)
                port = ready[1]
                device_port = port
                if android:
                    device_port = subprocess.check_output(["adb", "reverse", "tcp:0", "tcp:" + port], text=True).strip()
                    if not device_port.isdecimal():
                        sys.exit("adb did not return a loopback port")
                    cleanup.callback(subprocess.run, ["adb", "reverse", "--remove", "tcp:" + device_port], check=True)
                subprocess.run([value.replace("{port}", device_port) for value in command], check=True,
                               env=dict(os.environ, TEST_RUNNER_CHRONICLE_TLS_PROBE_PORT=port))
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    sys.exit("No complete loopback handshake arrived from the app")
            finally:
                if server.poll() is None:
                    server.kill()
                server.wait()
        hello = trace.read_text().partition("ClientHello,")[2]
        groups = re.search(r"extension_type=supported_groups\(10\)[^\n]*\n(.*?)(?=\n *extension_type=|\Z)", hello, re.S)
        if not groups:
            sys.exit("The app sent no ClientHello with supported_groups")
        offered = [line.strip() for line in groups[1].splitlines()]
        print("ClientHello supported_groups:", ", ".join(offered))
        if "X25519MLKEM768 (4588)" not in offered:
            sys.exit("The upload client did not offer X25519MLKEM768")


if __name__ == "__main__":
    main(sys.argv[1:])
