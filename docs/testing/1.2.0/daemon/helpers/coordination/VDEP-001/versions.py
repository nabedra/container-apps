#!/usr/bin/env python3
"""Verify incompatible admin API requests through each controller's TLS listener."""
import http.client
import json
import os
from urllib.parse import urlsplit

from nabedra_container_apps._key import ApiKey


origin = os.environ["NCA_ENDPOINT"].rsplit(".", 1)[0]
key = ApiKey.parse(os.environ["NCA_API_KEY"])
for suffix in (11, 12, 14):
    endpoint = urlsplit(f"{origin}.{suffix}:7400")
    auth = {"Authorization": f"Bearer {key.bearer()}"}

    def request(method, path, headers):
        connection = http.client.HTTPSConnection(endpoint.hostname, endpoint.port,
                                                  context=key.tls_context(), timeout=10)
        body = "{}" if method == "POST" else None
        try:
            connection.request(method, path, body, auth | headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    before_status, before = request("GET", "/v3/cluster/status", {})
    assert before_status == 200 and len(before["voter_ids"]) == 3 and before["machine_count"] == 4
    for path in ("/v2/deploy", "/v3/deploy"):
        status, response = request("POST", path, {"X-NCA-API-Version": "2"})
        assert status == 410, response
        assert response["error"]["code"] == "incompatible_api", response
        print(f"{endpoint.hostname} {path}: {status} {response['error']['code']}")
    assert request("GET", "/v3/cluster/status", {}) == (before_status, before)
