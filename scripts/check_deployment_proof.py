"""Check redacted ingress and worker storage receipts offline. See docs/test-plans/bplus-deployment.md."""

import argparse
import json
import re
from pathlib import Path
from time import time

PROFILES = ("direct", "sanitized-proxy")
MAX_AGE = 24 * 60 * 60
FLOOR_BYTES = 1 << 30
MAX_BYTES = 16 * 1024
VERIFIED = "verified"
INVALID = "unverified (invalid or missing evidence)"


def window(section, now):
    start, end = section["started_at"], section["finished_at"]
    return now - MAX_AGE <= start < end <= now


def matches_schema(section, integers, strings, flags=()):
    if not isinstance(section, dict):
        return False
    integers = ("started_at", "finished_at", *integers)
    return (
        set(section) == set(integers) | set(strings) | set(flags)
        and all(type(section[k]) is int and section[k] >= 0 for k in integers)
        and all(type(section[k]) is str for k in strings)
        and all(type(section[k]) is bool for k in flags)
    )


def ingress_result(record, profile, now):
    outcomes = {"a": "throttled", "a_spoofed": "throttled", "b": "session", "a_after_expiry": "session"}
    if not matches_schema(
        record, ("checked_at", "max_failures", "invalid_attempts", "lockout_seconds"), ("profile", *outcomes)
    ):
        return INVALID
    if profile not in PROFILES or record["profile"] != profile:
        return "unverified (ingress profile mismatch)"
    expiry = record["started_at"] + record["lockout_seconds"]
    if (
        not window(record, now)
        or not record["started_at"] <= record["checked_at"] < expiry <= record["finished_at"]
    ):
        return "unverified (stale or inconsistent timing)"
    if not record["invalid_attempts"] == record["max_failures"] > 0:
        return "unverified (login budget not exercised)"
    for key, expected in outcomes.items():
        if record[key] != expected:
            return f"failed ({key})"
    return VERIFIED


def storage_result(record, now):
    profile = {
        "policy": "required",
        "os": "linux",
        "daemon": "local",
        "driver": "overlay2",
        "filesystem": "xfs",
    }
    measurements = (
        "minimum_data_free_bytes",
        "minimum_daemon_free_bytes",
        "active_leases",
        "surviving_leases",
        "claims_under_pressure",
    )
    outcomes = (
        "layer_write_refused",
        "mirror_fallback",
        "cache_fallback",
        "sqlite_marker_read_back",
        "optional_stores_recovered",
        "queued_run_claimed",
    )
    requirements = ("project_quotas", "dedicated_fully_allocated_slots")
    if not matches_schema(record, measurements, profile, (*requirements, *outcomes)):
        return INVALID
    if any(record[k] != v for k, v in profile.items()) or not all(record[k] for k in requirements):
        return "unverified (unsupported storage profile)"
    if not window(record, now):
        return "unverified (stale or inconsistent timing)"
    if min(record["minimum_data_free_bytes"], record["minimum_daemon_free_bytes"]) < FLOOR_BYTES:
        return "failed (free space below floor)"
    if not record["active_leases"]:
        return "unverified (no active lease)"
    if record["active_leases"] != record["surviving_leases"] or record["claims_under_pressure"]:
        return "failed (lease or admission)"
    for key in outcomes:
        if not record[key]:
            return f"failed ({key})"
    return VERIFIED


def validate(record, revision, profile, now):
    if (
        not isinstance(record, dict)
        or set(record) - {"version", "revision", "ingress", "storage"}
        or type(record.get("version")) is not int
        or record["version"] != 1
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or record.get("revision") != revision
    ):
        return INVALID, INVALID
    return ingress_result(record.get("ingress"), profile, now), storage_result(record.get("storage"), now)


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous receipt")
    return fields


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--revision", required=True, help="expected full product commit")
    parser.add_argument("--ingress", required=True, choices=PROFILES)
    options = parser.parse_args(args)
    try:
        with options.receipt.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized receipt")
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        # Never echo supplied paths, keys or values into logs.
        record = None
    ingress, storage = validate(record, options.revision, options.ingress, int(time()))
    print(f"ingress: {ingress}")
    print(f"storage: {storage}")
    return int(ingress != VERIFIED or storage != VERIFIED)


if __name__ == "__main__":
    raise SystemExit(main())
