#!/usr/bin/env python3
"""Caddy's config as 1.2.5 renders it (daemon/src/proxy/mod.rs: render_with, set_lookups, handle_absent).

  config.py uploaded          load.test over HTTP and HTTPS, with a stored certificate
  config.py pebble            a.test and b.test from ACME, in.test internal, up.test uploaded. The only difference
                              from the product: the authority's address and root, which it leaves to Caddy's default.
"""
import json
import sys

RESOLVER, WAKE = "127.0.0.1:2053", "127.0.0.1:2054"
ABSENT = r"^dial tcp 255\.255\.255\.255:"
SAME = {"handle": [{"handler": "error", "status_code": "{http.error.status_code}", "error": "{http.error.message}"}]}


def upstream(name, balance):
    return {"handler": "reverse_proxy", "transport": {"protocol": "http", "dial_timeout": "1s"},
            "dynamic_upstreams": {"source": "a", "name": name + ".", "port": "18090", "refresh": "50ms",
                                  "resolver": {"addresses": ["udp/" + RESOLVER]}, "dial_timeout": "1s",
                                  "versions": {"ipv4": True}},
            "load_balancing": balance}


def absent(route):
    route["handle"] = [{"handler": "subroute", "routes": [{"handle": route["handle"]}], "errors": {"routes": [{
        "match": [{"vars_regexp": {"{http.error.message}": {"pattern": ABSENT}}}],
        "handle": [{"handler": "error", "status_code": 503, "error": "no upstreams available"}],
        "terminal": True}, SAME]}}]
    return route


def turn(retries):
    return {"selection_policy": {"policy": "round_robin"}, "retries": retries}


def route(host, name="web.upstreams.nca"):
    first = upstream(name, turn(2))
    first["health_checks"] = {"passive": {"fail_duration": "10s", "max_fails": 1}}
    return absent({"match": [{"host": [host]}], "handle": [{
        "handler": "subroute", "routes": [{"handle": [first]}],
        "errors": {"routes": [{"match": [
            {"vars_regexp": {"{http.error.message}": {"pattern": "^(?:no upstreams available|dial )"}}},
            {"method": ["GET"], "vars": {"{http.error.status_code}": ["502", "504"]}}],
            "handle": [upstream(name, turn(1))]}, SAME]}}], "terminal": True})


def wake(host, name="web.upstreams.nca"):
    named = "wake:" + name
    error = {"match": [{"host": [host], "expression": "{http.error.status_code} == 503"}], "handle": [
        {"handler": "reverse_proxy", "upstreams": [{"dial": WAKE}],
         "rewrite": {"method": "GET", "uri": "/wake/" + name},
         "transport": {"protocol": "http", "response_header_timeout": "35s"},
         "handle_response": [{"match": {"status_code": [2]}, "routes": [{"handle": [{"handler": "vars"}]}]}]},
        {"handler": "invoke", "name": named}], "terminal": True}
    woken = absent({"handle": [upstream(name.upper(), {
        "selection_policy": {"policy": "round_robin"}, "try_duration": "5s", "try_interval": "100ms"})]})
    return error, (named, woken)


def server(listen, hosts, automatic, extra_routes=()):
    waking = [wake(h) for h in hosts]
    return {"listen": [listen], "routes": [route(h) for h in hosts] + list(extra_routes) + [
        {"handle": [{"handler": "static_response", "status_code": 404}]}], "automatic_https": automatic,
        "errors": {"routes": [w[0] for w in waking]}, "named_routes": dict(w[1] for w in waking)}


kind = sys.argv[1]
if kind == "uploaded":
    http, https, stored, managed, policies = ["load.test"], ["load.test"], ["load.test"], [], []
else:
    http, https, stored = [], ["a.test", "b.test", "in.test", "up.test"], ["up.test"]
    managed = ["a.test", "b.test", "in.test"]
    policies = [{"subjects": ["in.test"], "issuers": [{"module": "internal"}]},
                {"subjects": ["a.test", "b.test"], "issuers": [{
                    "module": "acme", "ca": "https://127.0.0.1:14000/dir", "trusted_roots_pem_files": ["/pebble.pem"]}]}]
redirects = [h for h in https if h not in http]
redirect = [{"match": [{"host": redirects}], "handle": [{
    "handler": "static_response", "status_code": 308,
    "headers": {"Location": ["https://{http.request.host}{http.request.uri}"]}}], "terminal": True}] if redirects else []
secure = server(":443", https, {"disable_redirects": True, "skip_certificates": stored})
secure["tls_connection_policies"] = [{"match": {"sni": stored}, "certificate_selection": {"any_tag": ["nca:a1"]}}, {}]
clear = server(":80", http, {"disable": True}, redirect)
if not http:
    del clear["errors"], clear["named_routes"]
tls = {"certificates": {"load_files": [
    {"certificate": "/certs/a1/fullchain.pem", "key": "/certs/a1/key.pem", "tags": ["nca:a1"]}]}}
if managed:
    tls["certificates"]["automate"] = managed
    tls["automation"] = {"policies": policies}
json.dump({"admin": {"listen": "127.0.0.1:2019"}, "apps": {
    "http": {"metrics": {"per_host": True, "observe_catchall_hosts": True},
             "servers": {"nca_http": clear, "nca_https": secure}},
    "tls": tls}}, sys.stdout, indent=1)
