"""Capture policy: which requests are recorded, kept and profiled.

Recording is cheap, storing is not, so the decision is split in two:

1. **At request start** – :meth:`Sampler.ignored` drops ignored paths outright (static
   files, the Redline UI itself), the sample-rate dice are rolled once
   (:meth:`Sampler.roll`) and :meth:`Sampler.wants_profile` decides on profiling.
2. **At request end** – :meth:`Sampler.keep` stores the trace if the dice said so, *or* it
   was slow, *or* it failed, *or* it was explicitly profiled (or, provisionally, is a
   refactor-check call). The reason lands in ``trace.tags["sampled_by"]`` (``all`` /
   ``rate`` / ``slow`` / ``error`` / ``profile`` / ``check`` / ``run``).

With the defaults (``sample_rate=1.0``) every request is kept – the development setting.
In production lower ``sample_rate`` and rely on the slow/error safety nets.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl

from .conf import Settings

__all__ = ["PROFILE_FLAG_VALUES", "Sampler", "is_error", "profile_flag", "profile_requested"]

#: Values of ``?_redline=`` and ``X-Redline-Profile`` that ask for a flamegraph
#: (case-insensitive, surrounding whitespace ignored). Both adapters use these.
PROFILE_FLAG_VALUES = frozenset(("1", "true", "yes", "on", "profile"))


def profile_flag(value: str | bytes | None) -> bool:
    """Whether one ``_redline`` / ``X-Redline-Profile`` value asks for profiling."""
    if value is None:
        return False
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    return value.strip().lower() in PROFILE_FLAG_VALUES


def profile_requested(query: Any = None, header: str | bytes | None = None) -> bool:
    """The adapters' reading of "profile this request".

    ``query`` is the raw query string (``str``/``bytes``) or a mapping of parameter values
    (a value may be a list); ``header`` is the ``X-Redline-Profile`` header value. Any
    ``_redline`` value in :data:`PROFILE_FLAG_VALUES` – ``profile``, ``1``, ``true``,
    ``yes``, ``on`` – or such a header counts.
    """
    if profile_flag(header):
        return True
    if not query:
        return False
    values: Iterable[Any]
    if isinstance(query, (str, bytes)):
        text = query.decode("latin-1") if isinstance(query, bytes) else query
        if "_redline" not in text:  # the common case costs one substring check
            return False
        values = [v for k, v in parse_qsl(text, keep_blank_values=True) if k == "_redline"]
    elif isinstance(query, Mapping):
        raw = query.get("_redline")
        values = raw if isinstance(raw, (list, tuple)) else [raw]
    else:
        return False
    return any(profile_flag(v) for v in values if isinstance(v, (str, bytes)))


def is_error(status: int, error: bool = False) -> bool:
    """Whether a request counts as an *error* for sampling and endpoint stats.

    Any 5xx is an error; so is an unhandled exception – unless the framework turned it
    into a 4xx response (Django's ``Http404``, ``PermissionDenied``…), which is a client
    error, not a failure.
    """
    if status >= 500:
        return True
    return error and not 400 <= status < 500


class RunBudget:
    """A per-process token bucket for the requests tagged with a load run.

    It holds up to ``per_second`` tokens and refills at the same rate, so a burst of
    ``per_second`` requests is kept at once and then about ``per_second`` a second. ``0``
    means no cap. ``clock`` is injectable for tests.
    """

    def __init__(self, per_second: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_second = max(0, int(per_second))
        self._clock = clock
        self._tokens = float(self.per_second)
        self._last = clock()

    def take(self) -> bool:
        """Spend one token; ``False`` when the budget for this moment is used up."""
        if self.per_second == 0:
            return True
        now = self._clock()
        self._tokens = min(
            float(self.per_second), self._tokens + (now - self._last) * self.per_second
        )
        self._last = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False


class Sampler:
    """Applies the sampling and profiling rules of one :class:`Settings`."""

    def __init__(
        self,
        settings: Settings | None = None,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings or Settings()
        self._rng = rng
        self._run_budget = RunBudget(self.settings.run_sample_max_per_s, clock)
        prefixes, patterns = [], []
        for entry in self.settings.ignore_paths:
            if entry.startswith("^"):
                patterns.append(re.compile(entry))
            else:
                prefixes.append(entry)
        self._prefixes = tuple(prefixes)
        self._patterns = tuple(patterns)

    def ignored(self, path: str) -> bool:
        """Whether ``path`` must never be recorded (``ignore_paths`` or Redline disabled)."""
        if not self.settings.enabled:
            return True
        if self._prefixes and path.startswith(self._prefixes):
            return True
        return any(p.search(path) for p in self._patterns)

    def roll(self) -> bool:
        """The sample-rate dice for one request."""
        rate = self.settings.sample_rate
        return rate >= 1.0 or (rate > 0.0 and self._rng() < rate)

    def wants_profile(self, requested: bool = False) -> bool:
        """Should this request run under the profiler?

        ``requested`` is the adapter's reading of ``?_redline=profile`` or the
        ``X-Redline-Profile: 1`` header (:func:`profile_requested`); it only counts in
        ``opt_in``/``sampled`` modes.
        """
        mode = self.settings.profile
        if mode == "off":
            return False
        if mode == "all":
            return True
        if requested:
            return True
        if mode == "sampled":
            rate = self.settings.profile_sample_rate
            return rate >= 1.0 or (rate > 0.0 and self._rng() < rate)
        return False

    def keep(
        self,
        *,
        rolled: bool,
        status: int,
        duration_ms: float,
        error: bool = False,
        profiled: bool = False,
        check: bool = False,
        run: bool = False,
        run_probe: bool = False,
        run_mode: str = "sampled",
    ) -> str | None:
        """The ``sampled_by`` reason to store the trace, or ``None`` to drop it.

        ``error`` is whether the request raised; see :func:`is_error` (a 4xx is never an
        error, even when raised as an exception). ``check`` is whether the request carried
        an ``X-Redline-Check`` tag and the store validates those tags: it is then kept
        *provisionally* as ``"check"`` – the store's writer drops it unless the check run
        exists and is running (``CONTRACT.md`` §19.2), so a client cannot force storage.
        ``run`` is the same for an ``X-Redline-Run`` tag (a registered load run): kept as
        ``"run"`` so low-rate steps still produce traces; the writer drops it unless the run
        is known and running.
        """
        s = self.settings
        if rolled:
            return "all" if s.sample_rate >= 1.0 else "rate"
        if s.always_keep_errors and is_error(status, error):
            return "error"
        if duration_ms >= s.always_keep_slower_than_ms:
            return "slow"
        if profiled:
            return "profile"
        if check:
            return "check"
        if run:
            return self._run_keep(run_probe, run_mode)
        return None

    def _run_keep(self, probe: bool, mode: str) -> str | None:
        """The run branch: ``rec=full`` and the probe are always kept; otherwise the
        ``run_sample_rate`` dice and then the per-second budget decide."""
        if probe or mode == "full":
            return "run"
        rate = self.settings.run_sample_rate
        if rate < 1.0 and not (rate > 0.0 and self._rng() < rate):
            return None
        return "run" if self._run_budget.take() else None
