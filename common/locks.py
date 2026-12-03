"""Leased locks with fencing tokens, kept in Redis.

This is the proposal's "lock service". It lives in the same Redis that
holds the task queue instead of in a separate process, so it adds no new
single point of failure (see docs/proposal-feedback-response.md).

  * Lease: a lock is a Redis key with an expiry (`PX`). The holder renews it
    while it works. If the holder crashes, it stops renewing and the key
    expires on its own, so a dead worker can never hold a lock forever.
  * Fencing token: every successful acquire also takes the next number
    from one counter. The holder sends that number with its save, and the
    spec store refuses a save whose number is lower than one it has already
    accepted for the same lock. A worker that stalled, lost its lease and
    then woke up can therefore not overwrite the work of the worker that
    took over from it.

The key's value is "<owner>:<fence>", unique per acquire, so renew and
release only ever touch the caller's own lease.
"""

import time
from typing import Optional

import redis

FENCE_COUNTER = "lock:fence"

# KEYS[1] lock key, KEYS[2] fence counter; ARGV[1] owner, ARGV[2] lease ms.
# Returns the fencing token, or 0 if someone else holds the lock.
_ACQUIRE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
local fence = redis.call('INCR', KEYS[2])
redis.call('SET', KEYS[1], ARGV[1] .. ':' .. fence, 'PX', ARGV[2])
return fence
"""

# KEYS[1] lock key; ARGV[1] our value, ARGV[2] lease ms. 1 if still ours.
_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


class LockBusy(Exception):
    """Someone else held the lock for the whole wait."""


class Lease:
    def __init__(self, r: "redis.Redis", key: str, owner: str, fence: int, lease_ms: int) -> None:
        self.r, self.key, self.owner, self.fence, self.lease_ms = r, key, owner, fence, lease_ms
        self.value = "%s:%d" % (owner, fence)

    def renew(self) -> bool:
        """Extend the lease. False means it already expired and may belong to someone else."""
        return bool(self.r.eval(_RENEW, 1, self.key, self.value, self.lease_ms))

    def release(self) -> None:
        try:
            self.r.eval(_RELEASE, 1, self.key, self.value)
        except redis.RedisError:
            pass  # the lease expires on its own


def acquire(r: "redis.Redis", key: str, owner: str, lease_ms: int = 30000,
            wait_s: float = 0.0, poll_s: float = 0.5) -> Lease:
    """Take the lock, waiting up to `wait_s` seconds. Raises LockBusy."""
    deadline = time.monotonic() + wait_s
    while True:
        fence = int(r.eval(_ACQUIRE, 2, key, FENCE_COUNTER, owner, lease_ms))
        if fence:
            return Lease(r, key, owner, fence, lease_ms)
        if time.monotonic() >= deadline:
            holder: Optional[str] = r.get(key)
            raise LockBusy("%s is held by %s" % (key, holder or "someone"))
        time.sleep(poll_s)
