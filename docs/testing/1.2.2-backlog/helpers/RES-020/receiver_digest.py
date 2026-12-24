"""The digest of an event envelope: the same for a webhook body and for an item of `GET /v3/events`."""
import hashlib
import json


def digest(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
