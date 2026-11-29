"""Staff PIN and passphrase hashing with migration from legacy credentials."""
from __future__ import annotations

import hashlib
import hmac
import re

from argon2 import PasswordHasher, exceptions

_hasher = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1)


def hash_staff_pin(pin: str) -> str:
    return _hasher.hash(pin)


def verify_staff_pin(pin: str, stored: str) -> tuple[bool, bool]:
    """Return whether the credential is valid and needs rehashing."""
    if re.fullmatch(r"[0-9a-f]{64}", stored):
        valid = hmac.compare_digest(hashlib.sha256(pin.encode()).hexdigest(), stored)
        return valid, valid
    try:
        _hasher.verify(stored, pin)
        return True, _hasher.check_needs_rehash(stored)
    except (exceptions.VerificationError, exceptions.InvalidHashError):
        return False, False
