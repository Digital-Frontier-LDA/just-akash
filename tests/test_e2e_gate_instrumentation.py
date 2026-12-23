"""Invariants of the #273 gate instrumentation.

⛔ WHY THESE ARE TESTS AND NOT COMMENTS. The instrumentation exists because nobody
can say which mechanism produces `rc=0` with empty stdout on the lease-shell exec,
and every candidate gate fix was refuted for reasoning past that gap. Its whole
value is the DISTRIBUTION it will build. Each invariant below is one a
well-meaning change would break first, while appearing to improve the test.
"""

from __future__ import annotations

import ast
import pathlib

from just_akash.test_shell_e2e import _cmd_events, _cmd_logs

_MODULE = pathlib.Path(__file__).resolve().parents[1] / "just_akash" / "test_shell_e2e.py"
_SRC = _MODULE.read_text(encoding="utf-8")
_TREE = ast.parse(_SRC)

_PARENT = {}
for _node in ast.walk(_TREE):
    for _child in ast.iter_child_nodes(_node):
        _PARENT[_child] = _node


def _ancestors(node):
    while node in _PARENT:
        node = _PARENT[node]
        yield node


def _exec_call():
    """The step-4 `run_labeled(...)` that execs the probe command.

    #391 moved the call from `run` to `run_labeled` so a spent budget is the
    typed latency outcome; the anchor follows the call, the invariants below
    (one unbiased sample, no loop) are unchanged.
    """
    for node in ast.walk(_TREE):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_labeled"
        ):
            seg = ast.get_source_segment(_SRC, node) or ""
            if "hello from lease-shell" in seg and "exec" in seg:
                return node
    return None


def test_the_exec_probe_was_found():
    """A locator that finds nothing would make every assertion below vacuous."""
    assert _exec_call() is not None, "step-4 exec call not found — re-anchor, do not delete"


def test_step_4_exec_is_one_unbiased_sample():
    """⛔ DO NOT RETRY THE EXEC. The run's pass rate IS the per-exec success rate.

    This is the only #273 signal that exists. Wrapping the exec in a retry would
    raise the observed pass rate toward 1 while changing nothing about the
    underlying fault — it would look like a fix and would destroy the measurement
    that could produce one. The readiness POLL above it is a different thing and is
    deliberately left alone.
    """
    call = _exec_call()
    assert call is not None
    looped = [a for a in _ancestors(call) if isinstance(a, (ast.For, ast.While))]
    assert not looped, (
        "the step-4 exec is inside a loop — it must remain a single unbiased sample, "
        "because the run's pass rate is the per-exec success rate and a retry destroys it"
    )


def test_the_gate_verdict_is_recorded_on_every_run():
    """A histogram built only from failures is not a histogram.

    The GATE line must be emitted unconditionally after the readiness loop. Moving it
    inside a failure branch — an easy 'reduce log noise' change — would leave the
    distribution measuring only the runs that already went wrong, which is exactly
    the population it must not be conditioned on.
    """
    gate = [
        n
        for n in ast.walk(_TREE)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "log_info"
        and "GATE" in (ast.get_source_segment(_SRC, n) or "")
    ]
    assert len(gate) == 1, f"expected exactly one GATE emission, found {len(gate)}"
    guarded = [a for a in _ancestors(gate[0]) if isinstance(a, ast.If)]
    assert not guarded, (
        "the GATE line is inside a conditional — it must be emitted on EVERY run, "
        "pass or fail, or the time-to-ready distribution is conditioned on failure"
    )


def test_the_readiness_probe_cannot_escape_past_the_gate_line():
    """⛔ A conditional is not the only way to skip an unconditional statement.

    The first version of this file checked only that the GATE emission was outside
    any `if`. It was — and `run(..., timeout=30)` still sat OUTSIDE the poll's try,
    so a `subprocess.TimeoutExpired` escaped the loop, skipped GATE entirely and
    went to cleanup. The run that most needs a verdict — the one where the status
    probe hangs — was the one that emitted none. The guard passed while the
    invariant it names was violated, which is the defect this whole PR is about.
    (Reported by CodeRabbit on #276.)

    So: the probe must be inside a `try`, and that `try` must name TimeoutExpired.
    """
    # ⛔ EVERY PROBE, NOT THE FIRST ONE FOUND. This originally took the first match and
    # stopped — while the commit it belongs to claims it "swept the class rather than
    # the line", because the step-6 SSH cross-check has the identical shape. There are
    # TWO of these calls; the test pinned one, so deleting the guard from the other
    # would have stayed green. A test whose name says "the probe" while the code has
    # several is the same defect the GATE work is about, in the test layer.
    #
    # Not asserting a COUNT: a third probe is a legitimate change, and a hard-coded 2
    # would fail on it for the wrong reason. Every probe found must be guarded.
    polls = [
        node
        for node in ast.walk(_TREE)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run"
        # ⛔ ANCHORED ON THE BUILDER, not the command text. The commands are argument
        # VECTORS now (#282), so "just-akash status" no longer appears contiguously
        # anywhere — `_cmd_status` is what a reader greps for and what a refactor
        # would have to rename deliberately.
        and "_cmd_status(" in (ast.get_source_segment(_SRC, node) or "")
    ]
    assert polls, "no readiness probe found — re-anchor, do not delete"

    for poll in polls:
        where = f"line {poll.lineno}"
        tries = [a for a in _ancestors(poll) if isinstance(a, ast.Try)]
        assert tries, (
            f"the status probe at {where} is not inside a try — a TimeoutExpired will "
            "escape the loop and skip the GATE line, so 'recorded on every run' becomes "
            "false on exactly the runs worth recording"
        )
        handled = ast.dump(tries[0])
        assert "TimeoutExpired" in handled, (
            f"the try enclosing the status probe at {where} does not name "
            "TimeoutExpired, so a hung probe still escapes past the GATE emission"
        )


def test_every_streaming_probe_is_time_bounded():
    """`logs` and `events` stream. The CLI's own help says `--duration` exists to
    avoid "hanging when the provider holds a non-follow connection open".

    Unbounded, the diagnostic battery would stall for the full subprocess timeout on
    every failure — a diagnostic costing more than the bug it explains.

    ⛔ Now asserted on the BUILDER'S OUTPUT, not on a line of source. The previous
    form grepped `_diagnose_exec_failure` for a line containing "just-akash logs"
    and checked "--duration" was on it. Commands are argument vectors now (#282), so
    that substring does not exist anywhere and the check could only fail — it was
    pinned to the spelling, not the property.

    The property is stronger than the old one, too: the flag cannot be omitted at a
    call site, because the builder always emits it. So this checks the builder, then
    checks the battery actually goes through the builder.
    """
    for name, argv in (
        ("logs", _cmd_logs("123", tail=50, duration=10)),
        ("events", _cmd_events("123", duration=10)),
    ):
        assert "--duration" in argv, (
            f"the {name} probe is built without --duration — it streams, so this "
            f"hangs until the subprocess timeout on every exec failure: {argv}"
        )
        assert argv[argv.index("--duration") + 1] == "10", (
            f"the {name} probe's --duration has no value after it: {argv}"
        )

    fn = next(
        (
            n
            for n in ast.walk(_TREE)
            if isinstance(n, ast.FunctionDef) and n.name == "_diagnose_exec_failure"
        ),
        None,
    )
    assert fn is not None, "the diagnostic battery is gone — re-anchor, do not delete"
    body = ast.get_source_segment(_SRC, fn) or ""
    for builder in ("_cmd_logs(", "_cmd_events("):
        assert builder in body, (
            f"the battery no longer builds its probe with {builder} — if it "
            "constructs the vector inline, the --duration guarantee above stops "
            "applying to it"
        )


def test_no_poll_and_key_absent_and_value_render_as_different_strings():
    """⛔ The three facts that actually occur must not share a string.

    Measured against `just-akash status --json` (cli.py), not assumed:
    `"status"` is always present and always a string; `"ssh_host"` is set only
    `if ssh:`, so it is OMITTED when there is no endpoint yet. That makes
    key-absent the ORDINARY negative reading for ssh_host — data, not an error —
    and collapsing it with "no poll landed" is the defect this guards.

    An earlier revision used ONE sentinel and rendered key-absent as
    `unreported`, reintroducing exactly the collapse it was written to remove.

    Imported rather than restated, so a change to the renderer is tested and not
    diverged from.
    """
    import importlib

    mod = importlib.import_module("just_akash.test_shell_e2e")
    nopoll, absent, render = mod._NOPOLL, mod._ABSENT, mod._render

    assert render(nopoll) == "unreported"
    assert render(absent) == "absent"
    assert render("ready") == "'ready'"
    assert render(None) == "null"

    # the real invariant: every outcome is mutually distinguishable
    rendered = [render(nopoll), render(absent), render(None), render("ready")]
    assert len(set(rendered)) == 4, f"two facts share a rendering: {rendered}"

    # and for ssh_host's presence formatter, absent must not read as empty
    fmt = lambda v: "present" if v else "empty"  # noqa: E731
    assert render(absent, fmt) != render({}, fmt), (
        "an ssh_host key that was never sent reads the same as one sent empty"
    )


def _assigns_to(name):
    """Every Assign/AnnAssign in the module binding `name`."""

    def targets(n):
        if isinstance(n, ast.Assign):
            return n.targets
        if isinstance(n, ast.AnnAssign):
            return [n.target]
        return []

    return [
        n
        for n in ast.walk(_TREE)
        if any(isinstance(t, ast.Name) and t.id == name for t in targets(n))
    ]


def test_the_reported_wait_is_measured_not_scheduled():
    """⛔ A duration comes off the clock WHERE IT IS REPORTED.

    Two independent versions of one error lived in this block, and both reported
    short — the reassuring direction:

      - `gate_elapsed` was snapshotted at the TOP of each poll iteration, so it
        excluded that attempt's own 30s probe. On an all-timeout run — precisely
        the hung-probe case this instrumentation exists to measure — the sample
        under-reported by a full timeout. (Reported by Copilot on #276.)
      - the timeout message computed `10 + (max_attempts - 1) * poll_interval`,
        which silently assumes the probe returns instantly: it claimed 95s for a
        wait that really runs ~635s.

    All three assertions are kept because each is satisfiable by the other bugs:
    a per-iteration snapshot still derives from `time.monotonic()`, and a value
    correctly measured at emission can still be ignored by the line below it.
    """
    assigns = _assigns_to("gate_elapsed")
    assert len(assigns) == 1, (
        f"expected exactly one gate_elapsed assignment, found {len(assigns)} — a "
        "second one is how the per-iteration snapshot comes back"
    )

    looped = [a for a in _ancestors(assigns[0]) if isinstance(a, (ast.For, ast.While))]
    assert not looped, (
        "gate_elapsed is assigned inside the poll loop, so it excludes that attempt's "
        "own probe and under-reports an all-timeout run by a full 30s timeout"
    )

    seg = ast.get_source_segment(_SRC, assigns[0]) or ""
    assert "time.monotonic()" in seg, (
        "gate_elapsed no longer comes off the clock — a duration derived from "
        "max_attempts/poll_interval assumes the probe returns instantly"
    )

    waits = [ln for ln in _SRC.splitlines() if "Lease not active after" in ln]
    assert len(waits) == 1, "the timeout message moved — re-anchor, do not delete"
    assert "gate_elapsed" in waits[0], (
        "the timeout message does not report the measured wait; arithmetic over "
        "max_attempts/poll_interval claimed 95s for a ~635s all-timeout run"
    )


def test_the_observation_and_its_attempt_cannot_be_recorded_apart():
    """⛔ Two numbers printed as one measurement must describe the same moment.

    `gate_attempt` advances on EVERY attempt; a parse succeeds only on SOME. While
    the status lived in its own variable, a run that parsed at attempt 3 and then
    timed out through attempt 18 printed `attempt=18` beside a status actually read
    at attempt 3. Nothing in the line said so. (Reported by Copilot on #276.)

    The fix is structural rather than careful: one tuple, assigned once, so the
    disagreement cannot be expressed at all. This pins that structure — a later edit
    splitting them back into separate variables is precisely the regression, and it
    would look like a tidy-up.
    """
    loop = next(
        (
            (
                n
                for n in ast.walk(_TREE)
                if isinstance(n, ast.For)
                and "_cmd_status(" in (ast.get_source_segment(_SRC, n) or "")
            )
        ),
        None,
    )
    assert loop is not None, (
        "loop locator matched nothing — the shape it anchors to has moved. "
        "Re-anchor it rather than deleting the test, and do not let this "
        "arrive as a bare StopIteration with no statement of what was "
        "being looked for."
    )

    obs = [
        n
        for n in ast.walk(loop)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "last_obs" for t in n.targets)
    ]
    assert len(obs) == 1, f"expected ONE last_obs assignment in the poll loop, found {len(obs)}"
    assert isinstance(obs[0].value, ast.Tuple) and len(obs[0].value.elts) == 3, (
        "last_obs is no longer a 3-tuple — the attempt and the observation it produced "
        "must be written in a single statement or they will drift apart again"
    )
    first = obs[0].value.elts[0]
    assert isinstance(first, ast.Name) and first.id == "attempt", (
        "the first element of last_obs must be the loop's own `attempt`, so the status "
        "carries the attempt that actually produced it rather than the last one tried"
    )

    for name in ("gate_status", "gate_ssh"):
        stray = [
            n
            for n in ast.walk(loop)
            if isinstance(n, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(t, ast.Name) and t.id == name
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
            )
        ]
        assert not stray, (
            f"{name} is assigned inside the poll loop again — that split is exactly how "
            "the observation and the attempt number came to describe different moments"
        )


def test_step_six_names_why_the_ssh_cross_check_was_skipped():
    """⛔ THE SAME COLLAPSE THIS PR EXISTS TO REMOVE, one function further down.

    `_NOPOLL`/`_ABSENT` exist because "we never got a reading" and "we got one and
    the key was absent" are different facts. Step 6 was still merging them: a hung
    probe and an ordinary "no endpoint yet" both printed *"SSH key or endpoint not
    available"*. One is a lease that is not ready; the other is an instrument that
    never ran, and only the second means the cross-check was not actually attempted.

    Sweeping the try into step 6 fixed the ESCAPE and left the REPORTING collapse —
    the class was half-swept, which is exactly what "swept the class" should not mean.
    (Reported by CodeRabbit on #276.)

    Two halves, because either alone is satisfiable by the bug: the handler must
    separate a timeout from a parse failure, AND the skip line must actually say
    which happened. Recording a cause nothing reports is not reporting it.
    """
    # ⛔ INNERMOST, by span. The steps-3-5 `try:` encloses all of step 6, so its own
    # source segment contains this string too — a naive match finds the wrapper as
    # well as the probe and then asserts about the wrong node.
    candidates = [
        n
        for n in ast.walk(_TREE)
        if isinstance(n, ast.Try)
        and "ssh_host = status_data.get" in (ast.get_source_segment(_SRC, n) or "")
    ]
    assert candidates, "the step-6 ssh probe try moved — re-anchor, do not delete"
    probe = min(candidates, key=lambda n: (n.end_lineno or 0) - n.lineno)
    probes = [probe]

    # ⛔ A HANDLER CATCHING A TUPLE is the collapse; one catching TimeoutExpired ALONE
    # is the fix. Checking the names inside the handler is not enough — `subprocess.
    # TimeoutExpired` contributes "subprocess" too, so a naive "only one name" test
    # fails on correct code. The shape of `h.type` is what distinguishes them.
    timeout_alone = [
        h
        for h in probes[0].handlers
        if h.type is not None
        and not isinstance(h.type, ast.Tuple)
        and "TimeoutExpired" in (ast.get_source_segment(_SRC, h.type) or "")
    ]
    assert timeout_alone, (
        "TimeoutExpired does not have a handler of its own, so a hung probe and an "
        "unparsable one are recorded as the same thing — the collapse this PR removes "
        "upstream. handlers: "
        f"{[ast.get_source_segment(_SRC, h.type) for h in probes[0].handlers if h.type]}"
    )

    skip = [ln for ln in _SRC.splitlines() if "SSH cross-check skipped" in ln]
    assert skip, "the step-6 skip line moved — re-anchor, do not delete"
    assert any("ssh_probe" in ln for ln in skip), (
        "the skip line does not report the probe outcome, so the distinction the "
        "handler now records is discarded before anyone can read it"
    )
    assert any("missing=" in ln for ln in skip), (
        "the skip line does not say WHICH input was missing; ssh_key, ssh_host and "
        "ssh_port shared one sentence and the reader could not tell them apart"
    )
