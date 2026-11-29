"""Shared handlers for testing tools."""

from __future__ import annotations

import asyncio
from typing import Any

from godot_ai.protocol.timeouts import TEST_RUN_TIMEOUT_SEC
from godot_ai.runtime.direct import DirectRuntime

## #2236: two editors on one shared server — editor A playing, editor B's
## MCP client calls test_run. Two server-side defenses, both active only
## while two or more sessions are connected:
##
## 1. A playing gate: a playing target session fails fast with
##    EDITOR_NOT_READY/EDITOR_PLAYING (one live probe defeats a stale cache)
##    instead of receiving a test run.
## 2. A process-wide exclusive-run lock: concurrent test_run calls (from
##    any editor session) queue instead of overlapping. The queue wait and
##    the command round trip share one TEST_RUN_TIMEOUT_SEC budget, so the
##    caller always gets a timely TEST_RUN_TIMEOUT — never a hang. A run
##    that had to queue is dispatched with only the remaining budget, so the
##    plugin's abort ceiling stays inside the caller's deadline.
##
## A lone editor bypasses both: no gate, no queue, and the transport's own
## timeout surfaces exactly as it did before.
_TEST_RUN_GATE_LOCK = asyncio.Lock()

## Waits shorter than this keep the full budget; the plugin's own abort
## margin (CEILING_MARGIN_SEC, 10s) absorbs them.
_QUEUE_WAIT_SLACK_SEC = 1.0  # below CEILING_MARGIN_SEC in plugin/addons/godot_ai/handlers/test_handler.gd
## Mirrors the plugin's BUDGET_MIN_SEC. A smaller budget would be clamped
## up on the plugin side, letting the run outlive this call's deadline.
_MIN_QUEUED_RUN_BUDGET_SEC = 30.0  # BUDGET_MIN_SEC in plugin/addons/godot_ai/handlers/test_handler.gd


def _test_run_timeout_error(elapsed_sec: float, *, dispatched: bool) -> Exception:
    """Build the timely timeout error for the gated run window."""

    from godot_ai.godot_client.client import GodotCommandError
    from godot_ai.protocol.errors import ErrorCode

    if dispatched:
        detail = (
            f"aborted after {elapsed_sec:.1f}s awaiting the editor. "
            "Do not retry blindly: check editor_state, then fetch any partial "
            'results with test_manage(op="results_get").'
        )
    else:
        detail = (
            f"queued {elapsed_sec:.1f}s behind another test run and never sent to "
            "the editor. Retry after the in-flight run finishes."
        )
    return GodotCommandError(
        code=ErrorCode.TEST_RUN_TIMEOUT,
        message=(
            f"test_run did not complete within its {TEST_RUN_TIMEOUT_SEC:.0f}s budget ({detail})"
        ),
        data={
            "budget_sec": TEST_RUN_TIMEOUT_SEC,
            "outcome_unknown": dispatched,
            "retryable": not dispatched,
        },
    )


async def _refuse_if_playing(runtime: DirectRuntime) -> None:
    """Raise the shared EDITOR_PLAYING refusal if the target editor is playing."""

    session = runtime.get_active_session()
    if session is None or session.readiness != "playing":
        return
    ## The cache may be stale; one short probe defeats that. A failed
    ## probe (timeout/disconnect) trusts the cache — the run would not
    ## have gone through anyway. The refusal reuses the shared playing
    ## gate so the error shape cannot drift from other gated tools.
    from godot_ai.handlers._readiness import (
        _enforce_blocking_state,
        _probe_readiness,
    )

    probe = await _probe_readiness(runtime, session.session_id)
    session = runtime.get_session(session.session_id) or session
    if probe is None or session.readiness == "playing":
        game_status = probe.get("game_status") if probe is not None else None
        _enforce_blocking_state(session, game_status)


async def _dispatch_run(runtime: DirectRuntime, params: dict[str, Any], budget: float) -> dict:
    ## Thread the per-call budget into the command envelope so the plugin
    ## derives its between-test abort ceiling from the SAME budget that
    ## bounds this await — the two cannot drift. Old plugins ignore the
    ## extra key; the plugin clamps/validates on its side.
    params["timeout_budget_sec"] = budget
    return await runtime.send_command("run_tests", params, timeout=budget)


async def _run_exclusively(runtime: DirectRuntime, params: dict[str, Any]) -> dict:
    """Queue for the exclusive-run slot, then run within the remaining budget."""

    loop = asyncio.get_running_loop()
    started = loop.time()
    ## Fail fast before queueing: a playing target never takes a queue slot.
    await _refuse_if_playing(runtime)
    remaining = TEST_RUN_TIMEOUT_SEC - (loop.time() - started)
    try:
        async with asyncio.timeout(remaining):
            await _TEST_RUN_GATE_LOCK.acquire()
    except TimeoutError:
        raise _test_run_timeout_error(loop.time() - started, dispatched=False) from None
    try:
        budget = TEST_RUN_TIMEOUT_SEC
        if loop.time() - started >= _QUEUE_WAIT_SLACK_SEC:
            ## The editor may have started playing while we queued.
            await _refuse_if_playing(runtime)
            waited = loop.time() - started
            budget -= waited
            if budget < _MIN_QUEUED_RUN_BUDGET_SEC:
                raise _test_run_timeout_error(waited, dispatched=False)
        ## Deliberately no second deadline around the dispatch: the transport
        ## already bounds both the send and the response by ``budget``, and
        ## cancelling it from outside would hide the timeout from the
        ## per-session circuit breaker.
        try:
            return await _dispatch_run(runtime, params, budget)
        except TimeoutError:
            raise _test_run_timeout_error(loop.time() - started, dispatched=True) from None
    finally:
        _TEST_RUN_GATE_LOCK.release()


async def test_run(
    runtime: DirectRuntime,
    suite: str = "",
    test_name: str = "",
    exclude_test_name: str = "",
    verbose: bool = False,
) -> dict:
    params: dict[str, Any] = {}
    if suite:
        params["suite"] = suite
    if test_name:
        params["test_name"] = test_name
    if exclude_test_name:
        params["exclude_test_name"] = exclude_test_name
    if verbose:
        params["verbose"] = True

    if len(runtime.list_sessions()) < 2:
        return await _dispatch_run(runtime, params, TEST_RUN_TIMEOUT_SEC)
    return await _run_exclusively(runtime, params)


async def test_results_get(runtime: DirectRuntime, verbose: bool = False) -> dict:
    params: dict[str, Any] = {}
    if verbose:
        params["verbose"] = True
    return await runtime.send_command("get_test_results", params)
