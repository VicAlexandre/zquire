import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from zquire.core.serial_buffer import (
    DEFAULT_CAPACITY,
    Buffer,
    Lines,
    decode,
    event,
    log,
    log_filter,
    render,
)


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b""], []),
        ([b"no newline yet"], []),
        ([b"one\n"], [b"one"]),
        ([b"one\ntwo\nthr"], [b"one", b"two"]),
        ([b"sp", b"lit\n"], [b"split"]),
        ([b"\n\n"], [b"", b""]),
        ([b"a\r\n", b"b\r", b"\n"], [b"a\r", b"b\r"]),
    ],
)
def test_lines(chunks, expected):
    lines = Lines()
    assert [line for chunk in chunks for line in lines.feed(chunk)] == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"plain", ("plain", False)),
        (b"plain\r", ("plain", False)),
        (b"two\r\r", ("two", False)),
        (b"mid\rdle", ("dle", False)),
        ("µs".encode(), ("µs", False)),
        (b"bad \xff\xfe\r", ("bad \ufffd\ufffd", True)),
        (b"\xe2\x82", ("\ufffd", True)),
    ],
)
def test_decode(raw, expected):
    assert decode(raw) == expected


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("\x1b[1;32muart:~$ \x1b[m\x1b[8D\x1b[J<inf> main: boot", "<inf> main: boot"),
        ("\x1b[1;31m<err> fail\x1b[0m", "<err> fail"),
        ("abc\x1b[2Dx", "axc"),
        ("abc\x1b[D\x1b[K", "ab"),
        ("abc\x1b[0J", "abc"),
        ("abc\x1b[2Kx", "abcx"),
        ("abc\x1b[9D!", "!bc"),
        ("ab\x1b[1Dz\x1b[5Cy", "azy"),
        ("ab\b\bxy", "xy"),
        ("\bx", "x"),
        ("long\rhi", "hing"),
        ("a\x1b7b\x1b8", "ab"),
        ("x\x1b[?25ly", "xy"),
        ("", ""),
        ("abcdef\x1b[3D\x1b[Jx", "abcx"),
        ("abcdef\x1b[3D\x1b[Kx", "abcx"),
        ("abc\x1b[2D\x1b[0Jx", "ax"),
        ("abc\x1b[2D\x1b[my", "ayc"),
        ("abc\x1b[3D\x1b[1Cx", "axc"),
        ("abc\x1b[2Dx\x1b[m", "axc"),
        ("abc\bx", "abx"),
    ],
    ids=[
        "zephyr-prompt-redraw",
        "colours",
        "cursor-back-overwrites",
        "erase-to-end",
        "erase-explicit-0",
        "erase-whole-line-ignored",
        "back-clamps-at-start",
        "forward-clamps-at-end",
        "backspaces",
        "backspace-at-start",
        "carriage-return-overwrites",
        "two-byte-escapes",
        "private-sequence",
        "empty",
        "erase-display-mid-line",
        "erase-line-mid-line",
        "erase-explicit-0-mid-line",
        "other-sequences-erase-nothing",
        "cursor-forward",
        "overwrite-before-a-later-escape",
        "backspace-moves-one",
    ],
)
def test_render(text, shown):
    assert render(text) == shown


def filled(*texts, kind="rx"):
    buffer = Buffer()
    for text in texts:
        buffer.add(kind, text)
    return buffer


def containing(text):
    return lambda entry: text in entry["text"]


def texts(entries):
    return [entry["text"] for entry in entries]


def test_entries_are_numbered_from_one():
    buffer = Buffer()
    assert buffer.last_cursor() == 0
    assert [buffer.add("rx", t)["cursor"] for t in "abc"] == [1, 2, 3]
    assert buffer.last_cursor() == 3


def test_entry():
    entry = Buffer().add("tx", "hi")
    assert {k: v for k, v in entry.items() if k != "time"} == {
        "cursor": 1,
        "kind": "tx",
        "text": "hi",
        "invalid_utf8": False,
        "event": None,
        "log": None,
    }
    captured = datetime.fromisoformat(entry["time"])
    assert captured.utcoffset() == timedelta(0)
    assert timedelta(0) <= datetime.now(timezone.utc) - captured < timedelta(seconds=5)
    assert re.fullmatch(r".*T\d\d:\d\d:\d\d\.\d{3}\+00:00", entry["time"])


def test_invalid_utf8_flag():
    assert Buffer().add("rx", "\ufffd", True)["invalid_utf8"] is True


@pytest.mark.parametrize(
    ("cursor", "expected", "next_cursor"),
    [(0, ["a", "b", "c"], 3), (1, ["b", "c"], 3), (3, [], 3), (7, [], 7)],
)
def test_read_after_cursor(cursor, expected, next_cursor):
    result = filled("a", "b", "c").read(cursor, 200)
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, next_cursor)


@pytest.mark.parametrize(
    ("limit", "expected", "next_cursor"),
    [(2, ["a", "b"], 2), (3, ["a", "b", "c"], 3), (4, ["a", "b", "c"], 3)],
)
def test_read_limit(limit, expected, next_cursor):
    result = filled("a", "b", "c").read(0, limit)
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, next_cursor)


def test_filter_searches_anywhere_in_the_line_and_advances_past_the_rest():
    result = filled("x <err> 1", "ok", "<err> 2", "ok").read(0, 200, containing("<err>"))
    assert (texts(result["lines"]), result["next_cursor"]) == (["x <err> 1", "<err> 2"], 4)


def test_filter_with_limit_stops_after_the_last_match_returned():
    buffer = filled("e1", "ok", "e2", "ok", "e3")
    result = buffer.read(0, 2, containing("e"))
    assert (texts(result["lines"]), result["next_cursor"]) == (["e1", "e2"], 3)


def test_filter_matching_nothing():
    assert filled("a", "b").read(0, 200, containing("z")) == {
        "lines": [],
        "next_cursor": 2,
        "truncated": False,
    }


@pytest.mark.parametrize(
    ("cursor", "context_lines", "limit", "expected", "next_cursor"),
    [
        (0, 0, 200, ["m1", "m2"], 7),
        (0, 1, 200, ["a", "m1", "b", "c", "m2", "d"], 7),
        (0, 2, 200, ["a", "m1", "b", "c", "m2", "d", "e"], 7),
        (0, 9, 200, ["a", "m1", "b", "c", "m2", "d", "e"], 7),
        (2, 1, 200, ["c", "m2", "d"], 7),
        (3, 2, 200, ["b", "c", "m2", "d", "e"], 7),
        (0, 1, 3, ["a", "m1", "b"], 3),
        (0, 1, 4, ["a", "m1", "b", "m2"], 5),
        (0, 2, 1, ["m1"], 2),
        (1, 2, 2, ["a", "m1"], 2),
    ],
    ids=[
        "no-context",
        "one",
        "overlapping",
        "beyond-the-buffer",
        "from-a-cursor",
        "before-reaches-behind-the-cursor",
        "limit-cuts-after-context",
        "limit-trims-before-context",
        "limit-keeps-only-the-match",
        "limit-keeps-nearest-before",
    ],
)
def test_filter_with_context_lines(cursor, context_lines, limit, expected, next_cursor):
    buffer = filled("a", "m1", "b", "c", "m2", "d", "e")
    result = buffer.read(cursor, limit, containing("m"), context_lines)
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, next_cursor)


def test_context_lines_stop_at_dropped_lines():
    buffer = Buffer(capacity=3)
    for text in ("a", "b", "c", "m"):
        buffer.add("rx", text)
    result = buffer.read(0, 200, containing("m"), 5)
    assert (texts(result["lines"]), result["truncated"]) == (["b", "c", "m"], True)


def test_wait_finds_a_line_already_captured_after_the_cursor():
    result = filled("old ready", "x", "new ready").wait(re.compile("ready"), 1, 5, 200)
    assert (result["status"], result["line"]["cursor"], result["next_cursor"]) == (
        "matched",
        3,
        3,
    )
    assert texts(result["lines"]) == ["x"]


@pytest.mark.parametrize(
    ("limit", "expected"), [(1, ["c"]), (2, ["b", "c"]), (3, ["a", "b", "c"]), (4, ["a", "b", "c"])]
)
def test_lines_before_a_match_are_the_last_ones(limit, expected):
    result = filled("a", "b", "c", "ready").wait(re.compile("ready"), 0, 0, limit)
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, 4)


@pytest.mark.parametrize(
    ("lines", "matched"),
    [
        (["uart:~$ at AT+CFUN?", "+CFUN: 1"], 2),
        (["at AT+CFUN?", "at AT+CFUN?"], 2),
        (["+CFUN: 1"], 1),
        (["AT+CFUN? at", "+CFUN: 1"], 1),
    ],
    ids=["echo-after-prompt", "second-echo-matches", "no-echo", "not-an-echo"],
)
def test_wait_skips_the_first_echo(lines, matched):
    result = filled(*lines).wait(re.compile("CFUN"), 0, 0, 200, echo="at AT+CFUN?")
    assert (result["status"], result["line"]["cursor"]) == ("matched", matched)


def test_echo_only_skips_received_lines():
    buffer = filled("CFUN", kind="tx")
    buffer.add("rx", "CFUN")
    result = buffer.wait(re.compile("CFUN"), 0, 0, 200, echo="CFUN")
    assert result["status"] == "timeout"


def test_wait_ignores_sent_text():
    buffer = filled("ready", kind="tx")
    buffer.add("rx", "ready too")
    assert buffer.wait(re.compile("ready"), 0, 5, 200)["line"]["cursor"] == 2


def test_wait_for_a_line_still_to_come():
    buffer = filled("boot")
    adder = threading.Timer(0.2, buffer.add, ["rx", "app ready"])
    adder.start()
    started = time.monotonic()
    result = buffer.wait(re.compile("ready"), 1, 5, 200)
    adder.join()
    assert time.monotonic() - started < 2
    assert (result["status"], texts([result["line"]])) == ("matched", ["app ready"])


def test_wait_times_out_with_the_lines_seen():
    buffer = filled("before")
    adder = threading.Timer(0.05, buffer.add, ["rx", "during"])
    adder.start()
    started = time.monotonic()
    result = buffer.wait(re.compile("ready"), 1, 0.3, 200)
    adder.join()
    assert time.monotonic() - started >= 0.3
    assert result == {
        "status": "timeout",
        "line": None,
        "lines": result["lines"],
        "next_cursor": 2,
        "truncated": False,
    }
    assert texts(result["lines"]) == ["during"]


def test_zero_timeout_checks_once():
    assert filled("ready").wait(re.compile("ready"), 0, 0, 200)["status"] == "matched"
    assert filled("no").wait(re.compile("ready"), 0, 0, 200)["status"] == "timeout"


@pytest.mark.parametrize(
    ("limit", "expected", "next_cursor"),
    [(1, ["a"], 1), (2, ["a", "b"], 2), (3, ["a", "b", "c"], 3), (4, ["a", "b", "c"], 3)],
)
def test_timeout_lines_are_limited(limit, expected, next_cursor):
    result = filled("a", "b", "c").wait(re.compile("ready"), 0, 0, limit)
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, next_cursor)


def test_close_ends_a_wait():
    buffer = filled()
    closer = threading.Timer(0.1, buffer.close)
    closer.start()
    started = time.monotonic()
    result = buffer.wait(re.compile("ready"), 0, 10, 200)
    closer.join()
    assert time.monotonic() - started < 5
    assert (result["status"], result["line"]) == ("closed", None)


def test_wait_on_a_closed_buffer_still_finds_a_match():
    buffer = filled("ready")
    buffer.close()
    assert buffer.wait(re.compile("ready"), 0, 10, 200)["status"] == "matched"


@pytest.mark.parametrize(("pending", "expected"), [(b"", []), (b"uart:~$ ", [b"uart:~$ "])])
def test_flush_returns_the_unfinished_line_once(pending, expected):
    lines = Lines()
    lines.feed(b"done\n" + pending)
    assert lines.flush() == expected
    assert lines.flush() == []
    assert lines.feed(b"next\n") == [b"next"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("*** Booting Zephyr OS build v4.4.0 ***", "boot"),
        ("[00:00:00.010,000] <err> os: >>> ZEPHYR FATAL ERROR 19: Unknown error", "fatal_error"),
        ("E: >>> ZEPHYR FATAL ERROR 0: CPU exception on CPU 0", "fatal_error"),
        (">>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0", "kernel_panic"),
        ("ASSERTION FAIL [x == 1] @ src/main.c:12", "assertion"),
        ("ZEPHYR FATAL ERROR", "fatal_error"),
        ("*** Booting MCUboot v2.1.0 ***", None),
        ("Kernel panic", None),
        ("ASSERTION FAIL", None),
        ("uart:~$ ", None),
    ],
)
def test_events(text, expected):
    assert event(text) == expected
    assert Buffer().add("rx", text)["event"] == expected


@pytest.mark.parametrize("kind", ["tx", "flash", "disconnected"])
def test_only_received_lines_have_events(kind):
    assert Buffer().add(kind, "*** Booting Zephyr OS build v4.4.0 ***")["event"] is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[00:00:01.234,567] <wrn> zlet_mqtt: up", ("00:00:01.234,567", "wrn", "zlet_mqtt")),
        ("[00000123] <err> os: fault", ("00000123", "err", "os")),
        ("<inf> main: up", (None, "inf", "main")),
        ("<dbg> modem_cmux: rcvd ch:1", (None, "dbg", "modem_cmux")),
        ("[00:00:00.010,000]   <err> os:   MPU FAULT", ("00:00:00.010,000", "err", "os")),
        (
            "2026-12-02T03:34:05.016Z <err> bq27z746: x",
            ("2026-12-02T03:34:05.016Z", "err", "bq27z746"),
        ),
        ("2026-12-02 03:34:05.016 <inf> main: up", ("2026-12-02 03:34:05.016", "inf", "main")),
        ("[] <inf> main: up", ("", "inf", "main")),
        ("uart:~$ kernel version", None),
        ("uart:~$ <inf> main: up", None),
        ("12:00 x <inf> main: up", None),
        ("<inf> no colon", None),
        ("<warn> main: x", None),
        ("x <inf> main: y", None),
        ("[unclosed <inf> main: y", None),
    ],
    ids=[
        "formatted-time",
        "raw-time",
        "no-time",
        "colon-in-message",
        "extra-spaces",
        "bare-iso-time",
        "bare-time-in-two-words",
        "empty-brackets",
        "not-a-log-line",
        "prompt-before-prefix",
        "bare-word-not-starting-with-a-digit",
        "no-module-colon",
        "unknown-level",
        "prefix-not-at-start",
        "unclosed-time",
    ],
)
def test_log_prefix(text, expected):
    keys = ("time", "level", "module")
    fields = None if expected is None else dict(zip(keys, expected, strict=True))
    assert log(text) == fields
    assert Buffer().add("rx", text)["log"] == fields


@pytest.mark.parametrize("kind", ["tx", "flash", "disconnected"])
def test_only_received_lines_have_a_log(kind):
    assert Buffer().add(kind, "<inf> main: up")["log"] is None


def capped(count, capacity):
    buffer = Buffer(capacity)
    for n in range(1, count + 1):
        buffer.add("rx", f"line {n}")
    return buffer


def test_default_capacity():
    assert DEFAULT_CAPACITY == 50_000
    assert len(capped(50_001, DEFAULT_CAPACITY).read(0, 60_000)["lines"]) == 50_000


@pytest.mark.parametrize(("count", "first"), [(2, 1), (3, 1), (4, 2), (7, 5)])
def test_oldest_entries_are_dropped(count, first):
    buffer = capped(count, 3)
    result = buffer.read(0, 200)
    assert [e["cursor"] for e in result["lines"]] == list(range(first, count + 1))
    assert buffer.last_cursor() == count


@pytest.mark.parametrize(
    ("cursor", "truncated", "first"),
    [
        (0, True, 1001),
        (10, True, 1001),
        (999, True, 1001),
        (1000, False, 1001),
        (1050, False, 1051),
    ],
)
def test_reading_from_before_the_buffer(cursor, truncated, first):
    result = capped(1100, 100).read(cursor, 1)
    assert (result["truncated"], result["lines"][0]["cursor"], result["next_cursor"]) == (
        truncated,
        first,
        first,
    )


def test_reading_past_the_end_of_a_full_buffer():
    assert capped(5, 3).read(5, 200) == {"lines": [], "next_cursor": 5, "truncated": False}


@pytest.mark.parametrize(("cursor", "truncated"), [(1, True), (2, False)])
def test_wait_from_before_the_buffer(cursor, truncated):
    buffer = capped(5, 3)
    assert buffer.wait(re.compile("line 5"), cursor, 0, 200)["truncated"] is truncated
    assert buffer.wait(re.compile("never"), cursor, 0, 200)["truncated"] is truncated


def test_wait_notices_lines_dropped_while_waiting():
    buffer = capped(1, 2)

    def flood():
        for n in range(5):
            buffer.add("rx", f"flood {n}")

    flooder = threading.Timer(0.1, flood)
    flooder.start()
    result = buffer.wait(re.compile("never"), 1, 0.4, 200)
    flooder.join()
    assert result["truncated"] is True
    assert texts(result["lines"])[-1] == "flood 4"


def test_events_read_through_a_filter():
    buffer = filled("boot", "*** Booting Zephyr OS ***", "x", "ASSERTION FAIL [a] @ c:1")
    result = buffer.read(0, 200, lambda entry: entry["event"] is not None)
    assert [e["cursor"] for e in result["lines"]] == [2, 4]


LOG_LINES = [
    "<err> mqtt: lost",
    "<inf> mqtt: up",
    "<wrn> mqtt: slow",
    "<err> net: down",
    "plain text",
]


@pytest.mark.parametrize(
    ("level", "module", "expected"),
    [
        ("err", None, ["<err> mqtt: lost", "<err> net: down"]),
        ("wrn", None, ["<err> mqtt: lost", "<wrn> mqtt: slow", "<err> net: down"]),
        ("dbg", None, LOG_LINES[:4]),
        (None, "mqtt", LOG_LINES[:3]),
        ("wrn", "mqtt", ["<err> mqtt: lost", "<wrn> mqtt: slow"]),
        (None, "missing", []),
    ],
    ids=["errors", "warnings-and-worse", "every-level", "module", "both", "unknown-module"],
)
def test_log_filter(level, module, expected):
    result = filled(*LOG_LINES).read(0, 200, log_filter(level, module))
    assert (texts(result["lines"]), result["next_cursor"]) == (expected, 5)


def test_no_log_filter():
    assert log_filter(None, None) is None


def test_log_filter_leaves_out_sent_text():
    buffer = filled("<err> mqtt: lost", kind="tx")
    assert buffer.read(0, 200, log_filter("dbg", None))["lines"] == []


def test_wait_considers_only_kept_lines():
    buffer = filled("<inf> mqtt: ready", "<wrn> net: ready", "<err> mqtt: ready")
    result = buffer.wait(re.compile("ready"), 0, 0, 200, keep=log_filter("wrn", "mqtt"))
    assert (result["status"], result["line"]["cursor"], result["lines"]) == ("matched", 3, [])


def test_wait_timeout_returns_only_kept_lines():
    buffer = filled("<inf> mqtt: a", "<wrn> mqtt: b", "plain")
    result = buffer.wait(re.compile("never"), 0, 0, 200, keep=log_filter("wrn", None))
    assert (texts(result["lines"]), result["next_cursor"]) == (["<wrn> mqtt: b"], 3)


@pytest.mark.parametrize(
    ("echo_kept", "expected"),
    [(False, []), (True, ["<inf> sh: at"])],
    ids=["echo-filtered-out", "echo-kept"],
)
def test_echo_is_recognised_before_filtering(echo_kept, expected):
    echo = "<inf> sh: at" if echo_kept else "at"
    buffer = filled(echo, "<inf> sh: at")
    keep = log_filter("inf", None)
    result = buffer.wait(re.compile("at"), 0, 0, 200, echo=echo, keep=keep)
    assert (result["status"], result["line"]["cursor"], texts(result["lines"])) == (
        "matched",
        2,
        expected,
    )


def test_wait_without_a_pattern_waits_out_the_timeout():
    buffer = filled("before")
    adder = threading.Timer(0.05, buffer.add, ["rx", "ready"])
    adder.start()
    started = time.monotonic()
    result = buffer.wait(None, 1, 0.3, 200)
    adder.join()
    assert time.monotonic() - started >= 0.3
    assert (result["status"], result["line"], texts(result["lines"])) == (
        "elapsed",
        None,
        ["ready"],
    )
    assert result["next_cursor"] == 2


def test_close_ends_a_wait_without_a_pattern():
    buffer = filled()
    closer = threading.Timer(0.1, buffer.close)
    closer.start()
    assert buffer.wait(None, 0, 10, 200)["status"] == "closed"
    closer.join()


def test_wait_without_a_pattern_resumes_after_the_limit():
    result = filled("a", "b", "c").wait(None, 0, 0, 2)
    assert (result["status"], texts(result["lines"]), result["next_cursor"]) == (
        "elapsed",
        ["a", "b"],
        2,
    )
