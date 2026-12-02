import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone


class Lines:
    """Splits the bytes a port delivers into lines, holding back an unfinished one."""

    def __init__(self) -> None:
        self._pending = b""

    def feed(self, data: bytes) -> list[bytes]:
        *lines, self._pending = (self._pending + data).split(b"\n")
        return lines

    def flush(self) -> list[bytes]:
        pending, self._pending = self._pending, b""
        return [pending] if pending else []


def decode(raw: bytes) -> tuple[str, bool]:
    """Return a line's text as a terminal would show it, and whether it held invalid UTF-8."""
    try:
        return render(raw.decode()), False
    except UnicodeDecodeError:
        return render(raw.decode(errors="replace")), True


# A control sequence (ESC [ ... final byte), another escape, a cursor control character, or
# the end of the line, so the text after the last control is written too.
_CONTROL = re.compile(r"\x1b\[([0-?]*)[ -/]*([@-~])|\x1b[ -~]|[\r\b]|\Z")


def render(text: str) -> str:
    """Replay a line's cursor moves and erasures, as Zephyr's shell redraws its prompt with
    them, and drop every other escape sequence, such as colours."""
    shown: list[str] = []
    cursor = 0
    position = 0
    for control in _CONTROL.finditer(text):
        for character in text[position : control.start()]:
            shown[cursor : cursor + 1] = [character]
            cursor += 1
        position = control.end()
        final, parameter = control.group(2), control.group(1) or ""
        steps = int(parameter) if parameter.isdigit() else 1
        if control.group(0) == "\r":
            cursor = 0
        elif control.group(0) == "\b" or final == "D":
            cursor = max(cursor - steps, 0)
        elif final == "C":
            cursor = min(cursor + steps, len(shown))
        elif final in ("J", "K") and parameter in ("", "0"):
            del shown[cursor:]
    return "".join(shown)


DEFAULT_CAPACITY = 50_000

# The first that matches tags the line, so a kernel panic is not also a plain fatal error.
_EVENTS = [
    ("boot", re.compile(r"\*\*\* Booting Zephyr OS")),
    ("assertion", re.compile(r"ASSERTION FAIL \[")),
    ("kernel_panic", re.compile(r"ZEPHYR FATAL ERROR \d+: Kernel panic")),
    ("fatal_error", re.compile(r"ZEPHYR FATAL ERROR")),
]


def event(text: str) -> str | None:
    return next((name for name, pattern in _EVENTS if pattern.search(text)), None)


# Zephyr's log output: an optional time, then <level> module: message. Zephyr brackets the
# time, and a custom timestamp format may print it bare, as words that start with a digit.
_LOG = re.compile(
    r"(?:\[(?P<bracketed>[^\]]*)\]\s+|(?P<bare>(?:\d\S*\s+)+))?"
    r"<(?P<level>err|wrn|inf|dbg)>\s+(?P<module>[^\s:]+):"
)
LEVELS = ("err", "wrn", "inf", "dbg")


def log(text: str) -> dict | None:
    found = _LOG.match(text)
    if found is None:
        return None
    bare = found["bare"] and found["bare"].rstrip()
    time = found["bracketed"] if found["bracketed"] is not None else bare
    return {"time": time, "level": found["level"], "module": found["module"]}


def log_filter(level: str | None, module: str | None) -> Callable[[dict], bool] | None:
    if level is None and module is None:
        return None
    severity = LEVELS.index(level) if level is not None else len(LEVELS)

    def keep(entry: dict) -> bool:
        fields = entry["log"]
        return (
            fields is not None
            and LEVELS.index(fields["level"]) <= severity
            and module in (None, fields["module"])
        )

    return keep


class Buffer:
    """Captured entries, each numbered by a cursor that starts at 1."""

    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self._entries: list[dict] = []
        self._dropped = 0
        self._capacity = capacity
        self._changed = threading.Condition()
        self._closed = False

    def last_cursor(self) -> int:
        with self._changed:
            return self._dropped + len(self._entries)

    def _after(self, cursor: int) -> list[dict]:
        return self._entries[max(cursor - self._dropped, 0) :]

    def add(self, kind: str, text: str, invalid_utf8: bool = False) -> dict:
        with self._changed:
            entry = {
                "cursor": self._dropped + len(self._entries) + 1,
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "kind": kind,
                "text": text,
                "invalid_utf8": invalid_utf8,
                "event": event(text) if kind == "rx" else None,
                "log": log(text) if kind == "rx" else None,
            }
            self._entries.append(entry)
            if len(self._entries) > self._capacity:
                del self._entries[0]
                self._dropped += 1
            self._changed.notify_all()
            return entry

    def read(
        self,
        cursor: int,
        limit: int,
        keep: Callable[[dict], bool] | None = None,
        context_lines: int = 0,
    ) -> dict:
        """Lines before a match may come from before the cursor, as grep -B shows them."""
        lines: list[dict] = []
        next_cursor = cursor
        owed = 0
        with self._changed:
            truncated = cursor < self._dropped
            start = max(cursor - self._dropped, 0)
            for index in range(start, len(self._entries)):
                if len(lines) == limit:
                    break
                entry = self._entries[index]
                next_cursor = entry["cursor"]
                if keep is None or keep(entry):
                    shown = lines[-1]["cursor"] if lines else 0
                    before = self._entries[max(index - context_lines, 0) : index]
                    before = [e for e in before if e["cursor"] > shown]
                    # The match itself must fit, so the lines nearest it are kept.
                    room = limit - len(lines) - 1
                    lines.extend(before[max(len(before) - room, 0) :])
                    lines.append(entry)
                    owed = context_lines
                elif owed:
                    lines.append(entry)
                    owed -= 1
        return {"lines": lines, "next_cursor": next_cursor, "truncated": truncated}

    def wait(
        self,
        pattern: re.Pattern | None,
        cursor: int,
        timeout: float,
        limit: int,
        echo: str | None = None,
        keep: Callable[[dict], bool] | None = None,
    ) -> dict:
        """Wait for a received line matching pattern after cursor, or until timeout seconds.
        The first received line ending with echo, the device echoing what was sent, never
        matches."""
        deadline = time.monotonic() + timeout
        seen: list[dict] = []
        position = cursor
        truncated = False
        with self._changed:
            while True:
                truncated = truncated or position < self._dropped
                for entry in self._after(position):
                    position = entry["cursor"]
                    received = entry["kind"] == "rx"
                    if received and echo is not None and entry["text"].endswith(echo):
                        echo = None
                        if keep is not None and not keep(entry):
                            continue
                    elif keep is not None and not keep(entry):
                        continue
                    elif received and pattern is not None and pattern.search(entry["text"]):
                        return {
                            "status": "matched",
                            "line": entry,
                            # The lines nearest the match, as the cursor moves past it.
                            "lines": seen[-limit:],
                            "next_cursor": position,
                            "truncated": truncated,
                        }
                    seen.append(entry)
                remaining = deadline - time.monotonic()
                if self._closed or remaining <= 0:
                    break
                self._changed.wait(remaining)
        if len(seen) > limit:
            # Resume after the last line returned, so the rest can still be read.
            seen = seen[:limit]
            position = seen[-1]["cursor"]
        return {
            "status": "closed" if self._closed else "timeout" if pattern else "elapsed",
            "line": None,
            "lines": seen,
            "next_cursor": position,
            "truncated": truncated,
        }

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
