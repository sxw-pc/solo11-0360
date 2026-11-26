import re


class Rejected(Exception):
    """Expected, deterministic failure of a business command."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.result = {"status": "rejected", "code": code, **details}


def require(condition, code, **details):
    if not condition:
        raise Rejected(code, **details)


def exact(data, required, optional=()):
    require(isinstance(data, dict), "object_required")
    missing = sorted(set(required) - set(data))
    extra = sorted(set(data) - set(required) - set(optional))
    require(not missing and not extra, "invalid_fields", missing=missing, extra=extra)


def name(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", value),
            "invalid_identifier", value=value)
    return value


def integer(value, minimum=0, maximum=1_000_000_000):
    require(type(value) is int and minimum <= value <= maximum,
            "invalid_integer", value=value, minimum=minimum, maximum=maximum)
    return value


def choice(value, options):
    require(value in options, "invalid_choice", value=value, allowed=list(options))
    return value


def string(value, limit=4096):
    require(isinstance(value, str) and 0 < len(value) <= limit and
            not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value), "invalid_text")
    return value


def roster(value, limit=32):
    require(isinstance(value, list) and 0 < len(value) <= limit, "invalid_roster")
    return value


def one(db, sql, parameters, code, **details):
    row = db.execute(sql, parameters).fetchone()
    require(row is not None, code, **details)
    return row


def absent(db, sql, parameters, code):
    require(db.execute(sql, parameters).fetchone() is None, code)
