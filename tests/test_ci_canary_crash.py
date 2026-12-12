"""Throwaway CI canary: a batch must not read as green after a native crash.

This file exists only on the canary branch. It kills the pytest process with
SIGSEGV, so the batch writes no failing test case; the runner must still fail
the run and name the batch and its log.
"""

from __future__ import annotations

import os
import signal


def test_ci_canary_a_batch_can_die_without_a_failing_case():
    os.kill(os.getpid(), signal.SIGSEGV)
