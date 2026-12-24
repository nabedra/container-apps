#!/usr/bin/env python3
"""The DNS records of VTLS-004, at Cloudflare. Runs on the laptop only.

  dns.py --ids FILE create NAME IPV4     a new "DNS only" A record, noted in FILE
  dns.py --ids FILE update NAME IPV4     another address for a record that FILE holds
  dns.py --ids FILE delete NAME          remove the records FILE holds for NAME
  dns.py --ids FILE cleanup              remove every record FILE holds, and show that each is gone
  dns.py wait NAME IPV4                  until the zone's own servers give IPV4 (no token)
  dns.py resolve NAME                    what the resolver 1.1.1.1 says (no token)

The token (CF_ENV_FILE: a .env file with CLOUDFLARE_API_TOKEN) opens zones with real sites, and
Cloudflare can't narrow it to one name, so this script does: every zone but nabedra.com and every
name that does not end in .testing.nabedra.com is refused before the token is read and before any
call. A record is changed or deleted only when its ID is in FILE, which only `create` writes, and
it still has the name and the comment it was made with. The token is never printed.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ZONE = "nabedra.com"
SUFFIX = ".testing.nabedra.com"
COMMENT = "nca VTLS-004 check"
TTL = 60  # the least Cloudflare takes: an address changes when the stopped machine starts again
API = "https://api.cloudflare.com/client/v4"
LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
NAME = re.compile(rf"^({LABEL}\.)+testing\.nabedra\.com$")


class Refused(Exception):
    """Printed without a traceback. Never holds anything read from the .env file."""


def allowed_zone(zone: str) -> str:
    if zone != ZONE:
        raise Refused(f"refused, no call made: the zone {zone!r} is not {ZONE}")
    return zone


def allowed_name(name: str) -> str:
    # fullmatch, and no lower-casing or stripping first: what is checked is what is sent.
    if not NAME.fullmatch(name) or not name.endswith(SUFFIX) or len(name) > 253:
        raise Refused(f"refused, no call made: the name {name!r} does not end in {SUFFIX}")
    return name


def address(text: str) -> str:
    return str(ipaddress.IPv4Address(text))


def token() -> str:
    path = os.environ.get("CF_ENV_FILE")
    if not path:
        raise Refused("set CF_ENV_FILE to the .env file that holds CLOUDFLARE_API_TOKEN")
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as file:
            for line in file:
                found = re.match(r"\s*(?:export\s+)?CLOUDFLARE_API_TOKEN\s*=\s*(.*?)\s*$", line)
                if not found:
                    continue
                value = found.group(1)
                quoted = re.match(r"""(["'])(.*?)\1""", value)
                value = quoted.group(2) if quoted else value.split(" #")[0].strip()
                if re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
                    return value
                raise Refused("CLOUDFLARE_API_TOKEN in the .env file does not look like a token")
    except OSError as error:
        raise Refused(f"can't read the .env file: {error.strerror}") from None
    raise Refused("the .env file has no CLOUDFLARE_API_TOKEN")


class Cloudflare:
    def __init__(self) -> None:
        self._token = token()
        found = self.call("GET", "/zones", {"name": allowed_zone(ZONE)})
        if len(found) != 1 or found[0].get("name") != ZONE:
            raise Refused(f"Cloudflare did not give exactly the zone {ZONE}")
        self.records = f"/zones/{found[0]['id']}/dns_records"

    def call(self, method: str, path: str, query: dict | None = None, body: dict | None = None, gone: bool = False):
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        request = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None)
        request.add_header("Authorization", f"Bearer {self._token}")
        request.add_header("Content-Type", "application/json")
        for left in (2, 1, 0):
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    return json.load(answer)["result"]
            except urllib.error.HTTPError as error:
                if gone and error.code == 404:
                    return None
                try:
                    said = "; ".join(f"{e.get('code')} {e.get('message')}" for e in json.load(error)["errors"])
                except (ValueError, KeyError, TypeError):
                    said = "no readable answer"
                raise Refused(f"Cloudflare answered {error.code} to {method}: {said}") from None
            except OSError as error:
                if not left or method == "POST":  # a repeated POST would make a second record
                    raise Refused(f"no answer from Cloudflare to {method}: {type(error).__name__}") from None
                time.sleep(3)

    def named(self, name: str) -> list[dict]:
        return self.call("GET", self.records, {"name": allowed_name(name)})

    def own(self, record_id: str, name: str) -> dict | None:
        """The record, if it is still there and still the one `create` made."""
        record = self.call("GET", f"{self.records}/{record_id}", gone=True)
        if record is None:
            return None
        if record.get("name") != allowed_name(name) or record.get("comment") != COMMENT:
            raise Refused(f"record {record_id} is no longer the one this check made for {name}: left alone")
        return record


def noted(ids: str) -> list[tuple[str, str]]:
    """(record ID, name) as `create` wrote them."""
    if not os.path.exists(ids):
        return []
    with open(ids, encoding="ascii") as file:
        rows = [line.split() for line in file if line.strip()]
    for record_id, name in rows:
        if not re.fullmatch(r"[0-9a-f]{32}", record_id):
            raise Refused(f"{ids} holds something that is no record ID")
        allowed_name(name)
    return [(record_id, name) for record_id, name in rows]


def forget(ids: str, record_id: str) -> None:
    rows = [row for row in noted(ids) if row[0] != record_id]
    with open(ids + ".new", "w", encoding="ascii") as file:
        file.writelines(f"{i} {n}\n" for i, n in rows)
    os.replace(ids + ".new", ids)


def body(name: str, ip: str) -> dict:
    return {"type": "A", "name": name, "content": ip, "ttl": TTL, "proxied": False, "comment": COMMENT}


def create(ids: str, name: str, ip: str) -> None:
    allowed_name(name)
    ip = address(ip)
    cloudflare = Cloudflare()
    if cloudflare.named(name):
        raise Refused(f"{name} has a record already: left alone")
    open(ids, "a").close()  # fails now, not after the record exists
    record = cloudflare.call("POST", cloudflare.records, body=body(name, ip))
    with open(ids, "a", encoding="ascii") as file:
        file.write(f"{record['id']} {name}\n")
    print(f"created {name} A {record['content']} proxied={record['proxied']} ttl={record['ttl']}")


def update(ids: str, name: str, ip: str) -> None:
    allowed_name(name)
    ip = address(ip)
    mine = [record_id for record_id, n in noted(ids) if n == name]
    if len(mine) != 1:
        raise Refused(f"{ids} holds {len(mine)} records of {name}, not one")
    cloudflare = Cloudflare()
    if cloudflare.own(mine[0], name) is None:
        raise Refused(f"the record of {name} is gone")
    cloudflare.call("PATCH", f"{cloudflare.records}/{mine[0]}", body=body(name, ip))
    print(f"updated {name} A {ip}")


def delete(ids: str, name: str | None) -> None:
    if name is not None:
        allowed_name(name)
    mine = [row for row in noted(ids) if name is None or row[1] == name]
    if not mine:
        print(f"nothing of {name or 'ours'} in {ids}")
        return
    cloudflare = Cloudflare()
    for record_id, named in mine:
        if cloudflare.own(record_id, named) is not None:
            cloudflare.call("DELETE", f"{cloudflare.records}/{record_id}")
        if cloudflare.call("GET", f"{cloudflare.records}/{record_id}", gone=True) is not None:
            raise Refused(f"{named} is still there after its deletion")
        left = [r for r in cloudflare.named(named) if r.get("comment") == COMMENT]
        forget(ids, record_id)
        print(f"deleted {named}: its ID answers 404, the zone lists {len(left)} records of ours by that name")


# Resolving, without the token and without the system's resolver, which would remember "no such name".


def doh(name: str, kind: str) -> dict:
    """The resolver 1.1.1.1 over HTTPS, at its second address 1.0.0.1: some home routers, the one of
    the laptop among them, keep 1.1.1.1 for themselves."""
    url = "https://1.0.0.1/dns-query?" + urllib.parse.urlencode({"name": name, "type": kind})
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            return json.load(answer)
    except OSError as error:
        raise Refused(f"no answer from the resolver: {type(error).__name__}") from None


def ask(server: str, name: str) -> list[str]:
    """The A records that `server` itself holds for `name`: one question, no recursion."""
    ident = os.urandom(2)
    question = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0\0\x01\0\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as link:
        link.settimeout(5)
        link.sendto(ident + b"\0\0\0\x01\0\0\0\0\0\0" + question, (server, 53))
        data = link.recv(4096)
    if data[:2] != ident:
        return []
    answers = struct.unpack("!H", data[6:8])[0]
    at = 12 + len(question)
    found = []
    for _ in range(answers):
        while data[at] and data[at] < 0xC0:
            at += 1 + data[at]
        at += 2 if data[at] >= 0xC0 else 1
        kind, _, _, size = struct.unpack("!HHIH", data[at : at + 10])
        at += 10
        if kind == 1 and size == 4:
            found.append(socket.inet_ntoa(data[at : at + size]))
        at += size
    return found


def own_servers() -> list[str]:
    names = [a["data"].rstrip(".") for a in doh(ZONE, "NS").get("Answer", []) if a["type"] == 2]
    return [socket.gethostbyname(n) for n in names]


def wait(name: str, ip: str) -> None:
    allowed_name(name)
    ip = address(ip)
    servers = own_servers()
    began = time.time()
    while time.time() < began + 120:
        try:
            if servers and all(ask(s, name) == [ip] for s in servers):
                print(f"the {len(servers)} name servers of {ZONE} tried give {ip} for {name} after {time.time() - began:.0f} s")
                return
        except OSError:
            pass
        time.sleep(2)
    raise Refused(f"the name servers of {ZONE} do not give {ip} for {name} after 120 s")


def resolve(name: str) -> None:
    allowed_name(name)
    said = doh(name, "A")
    found = [a["data"] for a in said.get("Answer", []) if a["type"] == 1]
    print(f"1.1.1.1 (asked at 1.0.0.1): {name} status {said['Status']} ({'no such name' if said['Status'] == 3 else 'ok'}), A {found}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zone", default=ZONE, help=f"refused unless {ZONE}")
    parser.add_argument("--ids", help="the file of the record IDs this run created")
    parser.add_argument("command", choices=["create", "update", "delete", "cleanup", "wait", "resolve"])
    parser.add_argument("args", nargs="*")
    given = parser.parse_args()
    wanted = {"create": 2, "update": 2, "delete": 1, "cleanup": 0, "wait": 2, "resolve": 1}[given.command]
    if len(given.args) != wanted:
        parser.error(f"{given.command} takes {wanted} arguments")
    allowed_zone(given.zone)
    if given.command == "wait":
        wait(*given.args)
    elif given.command == "resolve":
        resolve(*given.args)
    elif not given.ids:
        parser.error("--ids is required")
    elif given.command == "create":
        create(given.ids, *given.args)
    elif given.command == "update":
        update(given.ids, *given.args)
    else:
        delete(given.ids, given.args[0] if given.args else None)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Refused, ValueError) as refused:
        sys.exit(f"dns: {refused}")
