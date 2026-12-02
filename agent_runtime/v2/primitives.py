"""Shared identifiers and serialization; independent of persistence."""
import hashlib
import json
import uuid


def uid():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256((value if isinstance(value, str) else encode(value)).encode()).hexdigest()


class Conflict(ValueError):
    pass
