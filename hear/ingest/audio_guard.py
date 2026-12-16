"""Fail-closed guards for a receiver that may hold clip audio: a 24 h expiry and a memory cap.

    guard = AudioRetention(pool_root="/var/db/hear_rx/pool",
                           raw_trees=["/var/db/hear_rx/raw/clip_uploads"])
    guard.sweep_now()           # deletes every audio file older than max_age_s
    guard.refusal(now)          # None, or the reason a new clip must be refused

Owner rule: temporary audio is allowed, at most 24 hours, and nothing with a confirmed voice
(the speech gate is `hear.privacy.purge`). This module owns the 24 hours. It is fail-closed:
a sweep that raised, could not delete a file, or has not run for two intervals makes
`refusal()` return a reason, and the receiver refuses new clip uploads until a sweep succeeds.
`max_age_s` above 24 h is a configuration error, not a setting.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

#: The owner's ceiling. A larger configured age is refused at construction.
MAX_AUDIO_AGE_S = 24 * 3600
#: How often the background sweep runs, and so how far past `max_age_s` a file can live.
DEFAULT_INTERVAL_S = 300.0

REASON_STALE = "audio_retention_unavailable"
REASON_FULL = "audio_quota_full"


def expire_tree(root: str, max_age_s: float, now: float) -> Dict[str, int]:
    """Delete every regular file under `root` whose mtime is older than `max_age_s`, then any
    directory left empty. Symlinks are removed, never followed."""
    out = {"files_deleted": 0, "bytes_deleted": 0, "failed": 0, "bytes_remaining": 0}
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if now - st.st_mtime <= max_age_s:
                out["bytes_remaining"] += st.st_size
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError:
                out["failed"] += 1
                out["bytes_remaining"] += st.st_size
                continue
            out["files_deleted"] += 1
            out["bytes_deleted"] += st.st_size
        if dirpath != root:
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
    return out


class AudioRetention:
    """The 24 h rule for one receiver: stored clips under `pool_root` and every file under
    `raw_trees` (upload staging, retained raw batch frames)."""

    def __init__(self, *, pool_root: str, raw_trees: Iterable[str],
                 max_age_s: float = MAX_AUDIO_AGE_S,
                 interval_s: float = DEFAULT_INTERVAL_S,
                 audio_cap_bytes: Optional[int] = None,
                 clock: Callable[[], float] = time.time):
        max_age_s = float(max_age_s)
        if not 0 < max_age_s <= MAX_AUDIO_AGE_S:
            raise ValueError("audio max age must be in (0, %d] seconds, got %r"
                             % (MAX_AUDIO_AGE_S, max_age_s))
        if not interval_s > 0:
            raise ValueError("audio sweep interval must be positive, got %r" % (interval_s,))
        self.pool_root = os.path.abspath(pool_root)
        self.raw_trees: List[str] = [os.path.abspath(p) for p in raw_trees]
        self.max_age_s = max_age_s
        self.interval_s = float(interval_s)
        self.audio_cap_bytes = audio_cap_bytes
        self.clock = clock
        self.last_ok: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last: Dict[str, Any] = {}
        self.audio_bytes = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def sweep_now(self) -> Dict[str, Any]:
        from hear import clips as clip_store  # numpy closure: only a receiver that sweeps pays it

        now = self.clock()
        with self._lock:
            try:
                pool = clip_store.expire(self.pool_root, self.max_age_s, now)
                trees = [expire_tree(p, self.max_age_s, now) for p in self.raw_trees]
                failed = pool["failed"] + sum(t["failed"] for t in trees)
                remaining = clip_store.audio_bytes(self.pool_root) + sum(
                    t["bytes_remaining"] for t in trees)
            except Exception as exc:  # any fault leaves last_ok where it was: fail closed
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                raise
            self.last = {
                "at": now,
                "files_deleted": pool["files_deleted"] + pool["tmp_deleted"]
                + sum(t["files_deleted"] for t in trees),
                "failed": failed,
                "bytes_remaining": remaining,
            }
            self.audio_bytes = remaining
            if failed:
                self.last_error = "%d expired file(s) could not be deleted" % failed
            else:
                self.last_ok = now
                self.last_error = None
            return dict(self.last)

    def refusal(self, now: Optional[float] = None) -> Optional[str]:
        """None when a new clip may be accepted; otherwise the reason code to refuse it."""
        now = self.clock() if now is None else now
        if self.last_ok is None or now - self.last_ok > 2 * self.interval_s:
            return REASON_STALE
        if self.audio_cap_bytes is not None and self.audio_bytes >= self.audio_cap_bytes:
            return REASON_FULL
        return None

    def health(self) -> Dict[str, Any]:
        return {"max_age_s": self.max_age_s, "interval_s": self.interval_s,
                "last_ok": self.last_ok, "last_error": self.last_error,
                "audio_bytes": self.audio_bytes, "audio_cap_bytes": self.audio_cap_bytes,
                "refusal": self.refusal()}

    def start(self) -> None:
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._loop, name="hear-audio-retention",
                                       daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.sweep_now()
            except Exception:
                pass  # recorded in last_error; refusal() goes stale on its own

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout=timeout)
            self.thread = None


def max_rss_kib() -> int:
    """This process's peak resident set in KiB (`ru_maxrss` is KiB on Linux and FreeBSD)."""
    import resource
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


class RssWatchdog:
    """Exit the process once its peak RSS passes `max_rss_mb`; the supervisor restarts it.

    FreeBSD without RACCT has no enforced RSS limit, so this is the receiver's own hard cap,
    next to the address-space limit the rc script sets with `limits -v`.
    """

    def __init__(self, max_rss_mb: int, *, interval_s: float = 5.0,
                 read_kib: Callable[[], int] = max_rss_kib,
                 on_exceed: Callable[[int], None] = lambda kib: os._exit(75)):
        if max_rss_mb <= 0:
            raise ValueError("max_rss_mb must be positive")
        self.limit_kib = int(max_rss_mb) * 1024
        self.interval_s = interval_s
        self.read_kib = read_kib
        self.on_exceed = on_exceed
        self._stop = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def check(self) -> bool:
        """True when under the cap; calls `on_exceed(peak_kib)` and returns False otherwise."""
        kib = self.read_kib()
        if kib > self.limit_kib:
            self.on_exceed(kib)
            return False
        return True

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="hear-rss-watchdog", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            if not self.check():
                return

    def stop(self) -> None:
        self._stop.set()
