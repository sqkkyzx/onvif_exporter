"""Exercise the actual CLI and HTTP server inside a network-disabled Linux container."""

import http.client
import json
import os
import socket
import subprocess
import sys
import time


def request(method, path, expected, body=None):
    client = http.client.HTTPConnection("127.0.0.1", 9121, timeout=3)
    try:
        client.request(method, path, body=body, headers={"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != expected:
            raise RuntimeError(f"{method} {path} returned {response.status}, expected {expected}")
        return response.getheader("Content-Type"), response.read().decode()
    finally:
        client.close()


def check(version, command):
    if sys.platform != "linux" or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Run the packaged HTTP check inside Docker with --network none")
    process = subprocess.Popen(command, env={**os.environ, "ENABLE_CONTROL": "false"})
    try:
        deadline = time.monotonic() + 40
        while process.poll() is None:
            try:
                content_type, body = request("GET", "/metrics", 200)
                break
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Exporter startup timed out") from None
                time.sleep(0.2)
        else:
            raise RuntimeError(f"Exporter exited before startup ({process.returncode})")
        if not content_type.startswith("text/plain;") or "version=" not in content_type:
            raise RuntimeError("Unexpected metrics format")
        if not body.startswith(f"# onvif-exporter v{version} "):
            raise RuntimeError("Unexpected running version")
        for metric in (
            "onvif_exporter_onvif_in_flight 0", "onvif_exporter_cv_tasks_total 0",
            "onvif_exporter_audio_task_successes_total 0",
        ):
            if metric not in body.splitlines():
                raise RuntimeError(f"Missing initial sample {metric}")
        request("GET", "/probe", 422)
        request("GET", "/control", 405)
        request("POST", "/control", 404, "{}")
        _, schema = request("GET", "/openapi.json", 200)
        paths = json.loads(schema)["paths"]
        if "/control" in paths or "text/plain" not in paths["/probe"]["get"]["responses"]["200"]["content"]:
            raise RuntimeError("Unexpected probe or control API")
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
    print(f"ONVIF HTTP OK ({version}, startup, metrics, routes, shutdown)")


if __name__ == "__main__":
    check(sys.argv[1], sys.argv[2:])
