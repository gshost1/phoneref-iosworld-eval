"""Episode runner for phoneref: drive a PhoneBackend with a policy function."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from phoneref.backend import PhoneBackend
from phoneref.tree import Snapshot


class PolicyTransportError(RuntimeError):
    """The model endpoint could not be reached or refused the request: not a model mistake, so not scored."""


@dataclass
class StepRecord:
    step: int
    tool: str
    arguments: dict[str, Any]
    observation: str
    screen: str = ""
    asked_user: bool = False
    question: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EpisodeResult:
    task: str
    completed: bool
    summary: str
    steps: list[StepRecord]
    loop_detected: bool
    waiting_for_user: bool
    pending_question: str = ""
    paused: bool = False  # time budget ran out mid-task; resume by calling _run_state again

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "completed": self.completed,
            "summary": self.summary,
            "steps": [s.to_dict() for s in self.steps],
            "loop_detected": self.loop_detected,
            "waiting_for_user": self.waiting_for_user,
            "pending_question": self.pending_question,
        }


PolicyFn = Callable[[str, Snapshot, list[StepRecord]], tuple[str, dict[str, Any]]]


class ScriptedPolicy:
    """Replay a fixed list of {"tool": ..., "arguments": {...}} actions."""

    def __init__(self, actions: list[dict[str, Any]]) -> None:
        self.actions: list[dict[str, Any]] = list(actions)
        self._index = 0

    @property
    def index(self) -> int:
        return self._index

    def reset(self) -> None:
        self._index = 0

    def __call__(
        self, task: str, snapshot: Snapshot, history: list[StepRecord]
    ) -> tuple[str, dict[str, Any]]:
        if self._index >= len(self.actions):
            return ("done", {"summary": "done"})
        action = self.actions[self._index]
        self._index += 1
        if "tool" in action:
            tool = action["tool"]
            args = dict(action.get("arguments") or {})
        else:
            # Tolerate {"tap": {"ref": "@e1"}} style.
            if len(action) != 1:
                raise ValueError(f"Invalid scripted action {action!r}")
            tool, raw_args = next(iter(action.items()))
            args = dict(raw_args or {}) if isinstance(raw_args, dict) else {}
        return (str(tool), args)


def _action_key(tool: str, arguments: dict[str, Any]) -> str:
    return tool + ":" + json.dumps(arguments, sort_keys=True, default=str)


def _trailing_repeat_count(steps: list[StepRecord]) -> int:
    if not steps:
        return 0
    last = steps[-1]
    if last.error or last.tool in ("done", "ask_user"):
        return 0
    key = _action_key(last.tool, last.arguments)
    count = 0
    for s in reversed(steps):
        if s.error or s.tool in ("done", "ask_user"):
            break
        if _action_key(s.tool, s.arguments) != key:
            break
        count += 1
    return count


LOOP_RECOVERY_ENV = "PHONEREF_LOOP_RECOVERY"
DEFAULT_MAX_SINGLE_CHAR_TYPING = 4

REPEAT_HINT = (
    "NOTE: you have repeated the same action several times without progress. Do not repeat it again. "
    "Re-read the latest screen and try a different element or approach (tap the field first, scroll, go back), "
    "or call ask_user / done if you are stuck."
)


def loop_recovery_default() -> bool:
    return os.environ.get(LOOP_RECOVERY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _single_char(rec: StepRecord) -> str:
    """The one character a `type` step typed ('' if it typed anything else)."""
    if rec.tool != "type":
        return ""
    text = rec.arguments.get("text")
    # Digits are excluded: typing "0" into four separate PIN/OTP boxes is legitimate, a stuck letter is not.
    return text if isinstance(text, str) and len(text) == 1 and not text.isdigit() else ""


def _trailing_single_char_typing(steps: list[StepRecord]) -> tuple[str, int]:
    """(char, n): the last n `type` steps each typed that same single character (failed attempts count)."""
    if not steps:
        return "", 0
    ch = _single_char(steps[-1])
    if not ch:
        return "", 0
    n = 0
    for s in reversed(steps):
        if _single_char(s) != ch:
            break
        n += 1
    return ch, n


def single_char_hint(ch: str, n: int) -> str:
    return (
        f"NOTE: you typed the single character {ch!r} {n} times in a row. Do not type one character at a time. "
        "Tap the input field if it is not focused, then call type once with the COMPLETE text; "
        "if typing is not working, try a different element or call ask_user / done."
    )


@dataclass
class _RunnerState:
    backend: PhoneBackend
    task: str
    policy_fn: PolicyFn
    max_steps: int = 25
    max_consecutive_repeats: int = 3
    steps: list[StepRecord] = field(default_factory=list)
    snapshot: Snapshot | None = None
    consecutive_repeats: int = 0
    last_key: str = ""
    deadline: float | None = None  # time.monotonic() value; checked between steps
    max_single_char_typing: int = DEFAULT_MAX_SINGLE_CHAR_TYPING  # 0 disables the single-char guard
    loop_recovery: bool = field(default_factory=lambda: loop_recovery_default())  # inject one recovery hint at the first trigger, break on the next
    recovery_sent: bool = False
    guard_floor: int = 0  # steps before this index no longer count toward loop detection


def _loop_reason(state: _RunnerState, tool: str) -> tuple[str, str] | None:
    """(summary, hint) when a loop guard fires on the latest step, else None."""
    window = state.steps[state.guard_floor:]
    if state.max_single_char_typing > 0:
        ch, n = _trailing_single_char_typing(window)
        if n >= state.max_single_char_typing:
            return (
                f"loop detected: repeated single-character typing ({ch!r} x{n})",
                single_char_hint(ch, n),
            )
    if tool != "done" and state.consecutive_repeats >= state.max_consecutive_repeats:
        return ("loop detected: repeated action", REPEAT_HINT)
    return None


def _loop_result(state: _RunnerState, tool: str) -> EpisodeResult | None:
    """Apply the loop guard: None to continue (possibly after injecting the one recovery hint), else the failure."""
    found = _loop_reason(state, tool)
    if found is None:
        return None
    summary, hint = found
    if state.loop_recovery and not state.recovery_sent and state.steps:
        # Append to the newest observation only: earlier turns stay byte-identical (prefix-cache stable).
        last = state.steps[-1]
        if last.error:
            last.error = f"{last.error}\n{hint}"
        else:
            last.observation = f"{last.observation}\n{hint}" if last.observation else hint
        state.recovery_sent = True
        state.guard_floor = len(state.steps)
        state.consecutive_repeats = 0
        state.last_key = ""
        return None
    if state.recovery_sent:
        summary += " (recovery hint ignored)"
    return EpisodeResult(
        task=state.task,
        completed=False,
        summary=summary,
        steps=state.steps,
        loop_detected=True,
        waiting_for_user=False,
    )


def _run_state(
    state: _RunnerState,
    user_reply_fn: Callable[[str], str] | None = None,
) -> EpisodeResult:
    backend = state.backend
    if state.snapshot is None:
        try:
            state.snapshot = backend.snapshot()
        except Exception as exc:  # noqa: BLE001
            return EpisodeResult(
                task=state.task,
                completed=False,
                summary=f"snapshot failed: {exc}",
                steps=state.steps,
                loop_detected=False,
                waiting_for_user=False,
            )
    if state.steps:
        state.consecutive_repeats = _trailing_repeat_count(state.steps[state.guard_floor:])
        if state.steps[-1].tool not in ("done", "ask_user") and not state.steps[-1].error:
            state.last_key = _action_key(state.steps[-1].tool, state.steps[-1].arguments)

    steps_at_start = len(state.steps)
    while len(state.steps) < state.max_steps:
        # Pause between steps once the budget is spent, but always make progress (>= 1 step per call).
        if state.deadline is not None and len(state.steps) > steps_at_start and time.monotonic() >= state.deadline:
            return EpisodeResult(
                task=state.task,
                completed=False,
                summary="time budget used; task paused",
                steps=state.steps,
                loop_detected=False,
                waiting_for_user=False,
                paused=True,
            )
        step_no = len(state.steps) + 1
        try:
            tool, arguments = state.policy_fn(state.task, state.snapshot, list(state.steps))
        except PolicyTransportError:
            raise  # endpoint failure, not a model mistake: the caller decides (eval leaves it unscored)
        except Exception as exc:  # noqa: BLE001
            rec = StepRecord(
                step=step_no,
                tool="",
                arguments={},
                observation="",
                screen=state.snapshot.screen if state.snapshot else "",
                error=str(exc),
            )
            state.steps.append(rec)
            return EpisodeResult(
                task=state.task,
                completed=False,
                summary=str(exc),
                steps=state.steps,
                loop_detected=False,
                waiting_for_user=False,
            )
        arguments = dict(arguments or {})
        screen_before = state.snapshot.screen if state.snapshot else ""
        try:
            outcome = backend.execute(
                tool,
                arguments,
                user_reply_fn=user_reply_fn if tool == "ask_user" else None,
            )
        except Exception as exc:  # noqa: BLE001
            rec = StepRecord(
                step=step_no,
                tool=tool,
                arguments=arguments,
                observation="",
                screen=screen_before,
                error=str(exc),
            )
            state.steps.append(rec)
            # A repeated failing action counts toward loop detection.
            key = _action_key(tool, arguments)
            if key == state.last_key and tool not in ("done", "ask_user"):
                state.consecutive_repeats += 1
            else:
                state.last_key = key
                state.consecutive_repeats = 1
            looped = _loop_result(state, tool)
            if looped is not None:
                return looped
            continue

        if outcome.snapshot is not None:
            state.snapshot = outcome.snapshot
        screen = state.snapshot.screen if state.snapshot else screen_before
        rec = StepRecord(
            step=step_no,
            tool=outcome.tool,
            arguments=outcome.arguments,
            observation=outcome.observation,
            screen=screen,
            asked_user=outcome.asked_user,
            question=outcome.question,
            error=outcome.error,
        )
        state.steps.append(rec)

        if outcome.tool == "done":
            return EpisodeResult(
                task=state.task,
                completed=True,
                summary=outcome.summary,
                steps=state.steps,
                loop_detected=False,
                waiting_for_user=False,
            )
        if outcome.asked_user:
            # If a reply was supplied and is non-empty, backend observation
            # already contains it and we can continue. Otherwise wait.
            waiting = True
            if user_reply_fn is not None:
                # Reconstruct reply from observation if present.
                if outcome.observation.startswith("USER_REPLY:"):
                    waiting = False
            if waiting:
                return EpisodeResult(
                    task=state.task,
                    completed=False,
                    summary="",
                    steps=state.steps,
                    loop_detected=False,
                    waiting_for_user=True,
                    pending_question=outcome.question,
                )
            state.consecutive_repeats = 0
            state.last_key = ""
            continue

        key = _action_key(outcome.tool, outcome.arguments)
        if key == state.last_key:
            state.consecutive_repeats += 1
        else:
            state.last_key = key
            state.consecutive_repeats = 1
        looped = _loop_result(state, outcome.tool)
        if looped is not None:
            return looped

    return EpisodeResult(
        task=state.task,
        completed=False,
        summary="max steps exceeded",
        steps=state.steps,
        loop_detected=False,
        waiting_for_user=False,
    )


def run_episode(
    backend: PhoneBackend,
    task: str,
    policy_fn: PolicyFn,
    *,
    max_steps: int = 25,
    max_consecutive_repeats: int = 3,
    max_single_char_typing: int = DEFAULT_MAX_SINGLE_CHAR_TYPING,
    loop_recovery: bool | None = None,
    user_reply_fn: Callable[[str], str] | None = None,
    record_path: Path | None = None,
) -> EpisodeResult:
    """Drive *backend* with *policy_fn*.

    Loop guard: `max_consecutive_repeats` identical actions or `max_single_char_typing` identical single-character
    `type` calls end the episode with loop_detected=True. With `loop_recovery` (default: PHONEREF_LOOP_RECOVERY,
    off) the first trigger instead appends a recovery hint to the latest observation and only the next trigger breaks.
    """
    state = _RunnerState(
        backend=backend,
        task=task,
        policy_fn=policy_fn,
        max_steps=max_steps,
        max_consecutive_repeats=max_consecutive_repeats,
        max_single_char_typing=max_single_char_typing,
        loop_recovery=loop_recovery_default() if loop_recovery is None else loop_recovery,
    )
    result = _run_state(state, user_reply_fn=user_reply_fn)
    if record_path is not None:
        write_trace_jsonl(record_path, result)
    return result


def write_trace_jsonl(
    path: Path | str,
    task_or_result: str | EpisodeResult,
    steps: list[StepRecord] | None = None,
    *,
    completed: bool = False,
    summary: str = "",
    loop_detected: bool = False,
    waiting_for_user: bool = False,
    pending_question: str = "",
) -> Path:
    """Write task metadata followed by one JSON object per step to *path*."""
    if isinstance(task_or_result, EpisodeResult):
        result = task_or_result
        task = result.task
        completed = result.completed
        summary = result.summary
        loop_detected = result.loop_detected
        waiting_for_user = result.waiting_for_user
        pending_question = result.pending_question
        step_list = result.steps
    else:
        task = str(task_or_result)
        step_list = list(steps or [])
    out = Path(path)
    if out.parent and str(out.parent):
        out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "type": "metadata",
        "task": task,
        "completed": completed,
        "summary": summary,
        "loop_detected": loop_detected,
        "waiting_for_user": waiting_for_user,
        "pending_question": pending_question,
    }
    with out.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(meta) + "\n")
        for rec in step_list:
            obj = rec.to_dict() if isinstance(rec, StepRecord) else dict(rec)  # type: ignore[arg-type]
            obj = {"type": "step", **obj}
            fh.write(json.dumps(obj) + "\n")
    return out
