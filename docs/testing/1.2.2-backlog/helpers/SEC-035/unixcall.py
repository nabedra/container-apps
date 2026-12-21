#!/usr/bin/env python3
"""Runs inside a machine container (as root, or as the user the caller names with runuser): sends a list of
HTTP requests to the daemon's Unix socket and prints the answers as JSON. The requests come as JSON on
stdin: {"socket": "/run/nca/nca.sock", "requests": [{"method", "path", "body", "bearer", "headers"}]}.
A bearer is never printed. Output: [{"status", "request_id", "code", "message", "body", "error"}].
"""
import http.client
import json
import socket
import sys


class UConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self.path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(60)
        s.connect(self.path)
        self.sock = s


def main():
    spec = json.load(sys.stdin)
    res = []
    for r in spec["requests"]:
        h = {"X-NCA-API-Version": "3", "Connection": "close"}
        if r.get("bearer"):
            h["Authorization"] = "Bearer " + r["bearer"]
        h.update(r.get("headers") or {})
        body = r.get("body")
        if body is not None:
            h["Content-Type"] = "application/json"
        c = UConn(spec.get("socket", "/run/nca/nca.sock"))
        row = {"method": r["method"], "path": r["path"]}
        try:
            try:
                c.request(r["method"], r["path"], body=body.encode() if isinstance(body, str) else body, headers=h)
            except (BrokenPipeError, ConnectionResetError) as e:
                # the daemon answered (403) before it read the body and closed the connection: the answer is in the buffer
                row["note"] = f"{type(e).__name__} while sending the body; the answer is read from the buffer"
            resp = c.getresponse()
            data = resp.read()
            row["status"] = resp.status
            row["request_id"] = resp.getheader("X-Request-Id")
            txt = data.decode("utf8", "replace")
            row["body"] = txt[:400]
            row["size"] = len(data)
            try:
                j = json.loads(txt)
                if isinstance(j, dict) and isinstance(j.get("id"), str):
                    row["id"] = j["id"]
                if isinstance(j, dict) and isinstance(j.get("error"), dict):
                    row["code"] = j["error"].get("code")
                    row["message"] = j["error"].get("message", "")[:300]
            except ValueError:
                pass
        except OSError as e:
            row["error"] = f"{type(e).__name__}: {e}"
        finally:
            c.close()
        res.append(row)
    json.dump(res, sys.stdout)


main()
