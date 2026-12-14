"""Wire identity and canonical UTF-8 encoding shared by history and commands."""

import hashlib
import json
import uuid

API_VERSION = "hub.v2.0"


def uid(prefix):
    return f"{prefix}-{uuid.uuid4().hex}"


def canonical(value):
    def check(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if not isinstance(k, str):
                    raise ValueError("non-string key")
                check(v)
        elif isinstance(x, list):
            for v in x:
                check(v)
        elif x is not None and not isinstance(x, str | bool):
            if type(x) is not int or abs(x) >= 2**53:
                raise ValueError("invalid number")

    check(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def conflict(code, field, expected, actual):
    return dict(
        schema_version=API_VERSION,
        error=code,
        diff=[dict(field=field, expected=expected, actual=actual)],
    )
