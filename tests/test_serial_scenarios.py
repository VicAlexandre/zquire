import codecs
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from pytest_bdd import given, parsers, scenario, then, when

from tests.serial_device import Device, captured
from tests.workspaces import fake_west_build, flash_port, t3
from zquire.core.context import Context
from zquire.core.workspace import locate
from zquire.tools import TOOLS, invoke

FEATURE = "features/serial.feature"


@scenario(FEATURE, "Read new output since a cursor")
def test_read_new_output_since_a_cursor():
    pass


@scenario(FEATURE, "Invalid UTF-8 from the device")
def test_invalid_utf8_from_the_device():
    pass


@scenario(FEATURE, "Shell prompt redraw and colours")
def test_shell_prompt_redraw_and_colours():
    pass


@scenario(FEATURE, "Filtered read advances the cursor")
def test_filtered_read_advances_the_cursor():
    pass


@scenario(FEATURE, "Wait for a pattern")
def test_wait_for_a_pattern():
    pass


@scenario(FEATURE, "Wait times out")
def test_wait_times_out():
    pass


@scenario(FEATURE, "Send a command and expect its reply")
def test_send_a_command_and_expect_its_reply():
    pass


@scenario(FEATURE, "Expected reply never arrives")
def test_expected_reply_never_arrives():
    pass


@scenario(FEATURE, "Filtered read with context")
def test_filtered_read_with_context():
    pass


@scenario(FEATURE, "Parse a Zephyr log line")
def test_parse_a_zephyr_log_line():
    pass


@scenario(FEATURE, "Parse a log line with a custom timestamp")
def test_parse_a_log_line_with_a_custom_timestamp():
    pass


@scenario(FEATURE, "A line that is not a log record")
def test_a_line_that_is_not_a_log_record():
    pass


@scenario(FEATURE, "Read warnings and errors from one module")
def test_read_warnings_and_errors_from_one_module():
    pass


@scenario(FEATURE, "Wait without a pattern")
def test_wait_without_a_pattern():
    pass


@scenario(FEATURE, "Send a shell command")
def test_send_a_shell_command():
    pass


@scenario(FEATURE, "Capture survives a reflash")
def test_capture_survives_a_reflash():
    pass


@scenario(FEATURE, "Board unplugged")
def test_board_unplugged():
    pass


@scenario(FEATURE, "Cursor older than the buffer")
def test_cursor_older_than_the_buffer():
    pass


@scenario(FEATURE, "Detect a fatal error")
def test_detect_a_fatal_error():
    pass


FATAL_ERROR_DUMP = [
    "[00:00:00.010,000] <err> os: ***** MPU FAULT *****",
    "[00:00:00.010,000] <err> os:   Data Access Violation",
    "[00:00:00.010,000] <err> os:   MMFAR Address: 0x0",
    "[00:00:00.010,000] <err> os: r0/a1:  0x00000000  r1/a2:  0x00000001  r2/a3:  0x00000000",
    "[00:00:00.010,000] <err> os: Faulting instruction address (r15/pc): 0x000002d6",
    "[00:00:00.010,000] <err> os: >>> ZEPHYR FATAL ERROR 19: Unknown error on CPU 0",
    "[00:00:00.010,000] <err> os: Current thread: 0x20000578 (main)",
    "[00:00:00.120,000] <err> os: Halting system",
]


@pytest.fixture
def outcome():
    return {}


@pytest.fixture
def root(tmp_path):
    root = fake_west_build(t3(tmp_path / "ws", "app"))
    (root / "app" / "src").mkdir()
    (root / "app" / "src" / "main.c").write_text("int main(void) { return 0; }\n")
    return root


@pytest.fixture
def call(root):
    context = Context(locate(root))
    call = lambda tool, **arguments: invoke(TOOLS[tool], arguments, context)  # noqa: E731
    yield call
    call("serial_close")


@pytest.fixture
def console(tmp_path, device):
    """The board's port as USB names it: a link that re-enumerating points elsewhere."""
    link = tmp_path / "console"
    link.symlink_to(device.port)
    return link


@pytest.fixture
def replugged():
    """The device the console comes back as after it re-enumerates."""
    device = Device()
    yield device
    device.close()


@given("a serial capture is open")
def capture_open(call, console):
    call("serial_open", port=str(console))


@given("a serial capture is open on a USB-CDC board")
def capture_open_on_a_board(call, console):
    call("build", application="app", board="nrf52840dongle/nrf52840")
    call("serial_open", port=str(console))


@given(parsers.parse("the buffer has dropped lines up to cursor {dropped:d}"))
def buffer_dropped(call, console, device, dropped):
    call("serial_open", port=str(console), buffer_lines=100)
    device.print("".join(f"line {n}\n" for n in range(1, dropped + 101)))
    captured(call, dropped + 100)


@given(parsers.parse("the device has printed {count:d} lines"))
def device_printed(device, call, count):
    device.print("".join(f"line {n}\r\n" for n in range(1, count + 1)))
    captured(call, count)


@given(parsers.parse('the buffer holds {count:d} lines, {matching:d} containing "{text}"'))
def buffer_holds(device, call, console, count, matching, text):
    call("serial_open", port=str(console))
    marked = set(range(count // (matching + 1), count, count // (matching + 1)))
    assert len(marked) == matching
    device.print(
        "".join(
            f"[00:00:{n:02}.000,000] {text if n in marked else '<inf>'} app: event {n}\r\n"
            for n in range(count)
        )
    )
    captured(call, count)


@when(parsers.parse("the device prints a line containing the bytes 0xFF 0xFE"))
def device_prints_invalid(device, call, outcome):
    device.print(b"bad \xff\xfe bytes\r\n")
    captured(call, 1)
    outcome["line"] = call("serial_read")["lines"][0]


@when(parsers.re(r'the device prints "(?P<text>[^"]*\\e[^"]*)"$'))
def device_prints_escapes(device, call, outcome, text):
    device.print(text.replace("\\e", "\x1b") + "\r\n")
    captured(call, 1)
    outcome["line"] = call("serial_read")["lines"][0]


@when(parsers.re(r'the device prints "(?P<text>[^"\\]*)"$'))
def device_prints(device, call, outcome, text):
    device.print(text + "\r\n")
    captured(call, 1)
    outcome["line"] = call("serial_read")["lines"][0]


@then(parsers.parse('the line\'s log has time "{time}", level "{level}" and module "{module}"'))
def log_fields(outcome, time, level, module):
    assert outcome["line"]["log"] == {"time": time, "level": level, "module": module}


@then("the line's log is null")
def no_log(outcome):
    assert outcome["line"]["log"] is None


@then(parsers.parse('the line is stored as "{text}"'))
def stored_as(outcome, text):
    assert outcome["line"]["text"] == text


@given(parsers.re(r"the buffer holds (?P<quoted>\"[^\"]+\"(?:(?:, | and )\"[^\"]+\")+)$"))
def buffer_holds_lines(device, call, console, quoted):
    call("serial_open", port=str(console))
    lines = re.findall(r'"([^"]+)"', quoted)
    device.print("".join(f"{line}\r\n" for line in lines))
    captured(call, len(lines))


@when(
    parsers.parse(
        'the agent calls "serial_read" with cursor {cursor:d}, level "{level}" '
        'and module "{module}"'
    )
)
def agent_reads_with_log_filters(call, outcome, cursor, level, module):
    outcome["result"] = call("serial_read", cursor=cursor, level=level, module=module)


@when(
    parsers.parse(
        'the agent calls "serial_read" with cursor {cursor:d}, filter "{filter}" '
        "and context_lines {lines:d}"
    )
)
def agent_reads_with_context(call, outcome, cursor, filter, lines):
    outcome["result"] = call("serial_read", cursor=cursor, filter=filter, context_lines=lines)


@then(parsers.re(r"the lines (?P<quoted>\"[^\"]+\"(?:(?:, | and )\"[^\"]+\")+) are returned$"))
def these_lines_returned(outcome, quoted):
    expected = re.findall(r'"([^"]+)"', quoted)
    assert [line["text"] for line in outcome["result"]["lines"]] == expected


@when(
    parsers.re(
        r'the agent calls "serial_read" with cursor (?P<cursor>\d+)'
        r'( and filter "(?P<filter>[^"]*)")?$'
    )
)
def agent_reads(call, outcome, cursor, filter):
    arguments = {"cursor": int(cursor)}
    if filter is not None:
        arguments["filter"] = filter
    outcome["result"] = call("serial_read", **arguments)


@when(parsers.parse('the agent calls "serial_wait" for "{pattern}" with timeout {timeout:d} s'))
def agent_waits(outcome, pattern, timeout):
    outcome["wait"] = ("serial_wait", {"pattern": pattern, "timeout_s": timeout})


@when(
    parsers.parse('the agent calls "serial_wait" without a pattern and with timeout {timeout:d} s')
)
def agent_waits_without_pattern(outcome, timeout):
    outcome["wait"] = ("serial_wait", {"timeout_s": timeout})


@when(parsers.parse('the device prints "{first}" and "{second}" meanwhile'))
def device_prints_meanwhile(device, call, outcome, first, second):
    printer = threading.Timer(0.2, device.print, [f"{first}\r\n{second}\r\n"])
    printer.start()
    tool, arguments = outcome["wait"]
    started = time.monotonic()
    outcome["result"] = call(tool, **arguments)
    outcome["waited"] = time.monotonic() - started
    printer.join()


@then(parsers.parse('the result is "{status}" after {seconds:d} s'))
def result_after(outcome, status, seconds):
    assert outcome["result"]["status"] == status
    assert seconds <= outcome["waited"] < seconds + 2


@given("a serial capture is open on a shell that echoes input")
def capture_open_on_a_shell(call, console):
    call("serial_open", port=str(console))


@when(
    parsers.re(
        r'the agent calls "serial_write" with "(?P<text>[^"]+)"(,| and) expect "(?P<expect>[^"]+)"'
        r"( and timeout (?P<timeout>\d+) s)?$"
    )
)
def agent_writes_and_expects(outcome, text, expect, timeout):
    arguments = {"text": text, "expect": expect}
    if timeout is not None:
        arguments["timeout_s"] = int(timeout)
    outcome["wait"] = ("serial_write", arguments)


@when(parsers.parse('the device echoes "{echo}" then prints "{reply}" and "{after}"'))
def device_echoes_and_replies(device, call, outcome, echo, reply, after):
    printer = threading.Timer(0.2, device.print, [f"{echo}\r\n{reply}\r\n{after}\r\n"])
    printer.start()
    tool, arguments = outcome["wait"]
    outcome["result"] = call(tool, **arguments)
    outcome["echo"] = echo
    printer.join()


@then("the lines before it are returned without the matched line")
def lines_before_the_match(outcome):
    assert [line["text"] for line in outcome["result"]["lines"]] == [outcome["echo"]]


@when(parsers.parse('the device prints "{text}" after {delay:d} s'))
def device_prints_later(device, call, outcome, text, delay):
    printer = threading.Timer(delay, device.print, [f"{text}\r\n"])
    printer.start()
    tool, arguments = outcome["wait"]
    outcome["result"] = call(tool, **arguments)
    printer.join()


@when(parsers.parse("the device prints nothing matching within {delay:d} s"))
def device_prints_nothing(device, call, outcome, delay):
    printer = threading.Timer(delay / 4, device.print, ["booting\r\n"])
    printer.start()
    tool, arguments = outcome["wait"]
    outcome["result"] = call(tool, **arguments)
    printer.join()


@when(parsers.re(r'the agent calls "serial_write" with "(?P<text>[^"]+)"$'))
def agent_writes(call, outcome, text):
    outcome["text"] = text
    outcome["result"] = call("serial_write", text=text)


@then(parsers.parse("{count:d} lines are returned"))
def lines_returned(outcome, count):
    assert len(outcome["result"]["lines"]) == count


@then(parsers.parse("the next cursor is {cursor:d}"))
def next_cursor_is(outcome, cursor):
    assert outcome["result"]["next_cursor"] == cursor


@then("the line is stored with U+FFFD in place of the invalid bytes")
def replaced(outcome):
    assert outcome["line"]["text"] == "bad �� bytes"


@then("the line is flagged as containing invalid UTF-8")
def flagged(outcome):
    assert outcome["line"]["invalid_utf8"] is True


@then("the line has a host timestamp and the next cursor")
def timestamp_and_cursor(outcome):
    captured_at = datetime.fromisoformat(outcome["line"]["time"])
    assert timedelta(0) <= datetime.now(timezone.utc) - captured_at < timedelta(seconds=10)
    assert outcome["line"]["cursor"] == 1


@then(parsers.parse('the result is the line "{text}"'))
def result_is_line(outcome, text):
    assert outcome["result"]["status"] == "matched"
    assert outcome["result"]["line"]["text"] == text


@then(parsers.parse('the result is "{status}"'))
def result_is(outcome, status):
    assert outcome["result"]["status"] == status
    assert [line["text"] for line in outcome["result"]["lines"]] == ["booting"]


@then(parsers.parse('"{sent}" is sent to the device'))
def sent_to_device(device, sent):
    expected = codecs.decode(sent, "unicode_escape").encode()
    assert device.received(len(expected) + 1, timeout=0.5) == expected


@then(parsers.parse('the buffer contains a "{kind}" entry with that text'))
def buffer_contains(call, outcome, kind):
    entries = call("serial_read")["lines"]
    assert [(e["kind"], e["text"]) for e in entries] == [(kind, outcome["text"])]
    assert entries[0]["cursor"] == outcome["result"]["cursor"]


@when('the agent calls "flash"')
def agent_flashes(root, call, console, replugged, outcome):
    flash_port(root, console, replugged.port, delay=0.5)
    outcome["result"] = call("flash")


@when("the port disappears")
def port_disappears(device, console):
    device.close()
    console.unlink()


@when("the device prints a Zephyr fatal error dump")
def device_prints_a_fatal_error(device, call, outcome):
    device.print("*** Booting Zephyr OS build v4.4.0 ***\n")
    device.print("".join(f"{line}\r\n" for line in FATAL_ERROR_DUMP))
    captured(call, 1 + len(FATAL_ERROR_DUMP))
    outcome["line"] = 2 + next(n for n, text in enumerate(FATAL_ERROR_DUMP) if "FATAL" in text)


def markers(call, kind):
    return [e for e in call("serial_read", limit=1000)["lines"] if e["kind"] == kind]


@then("the buffer contains a flash boundary")
def flash_boundary(call, outcome):
    assert outcome["result"]["warnings"] == []
    assert len(markers(call, "flash")) == 1


@then("lines printed by the new firmware appear after the boundary")
def new_firmware_after_boundary(call, replugged):
    boundary = markers(call, "flash")[0]["cursor"]
    replugged.print("*** Booting Zephyr OS build v4.4.0 ***\r\n")
    captured(call, boundary + 1)
    after = call("serial_read", cursor=boundary)["lines"]
    assert [(e["kind"], e["event"]) for e in after] == [("rx", "boot")]


@then(parsers.parse('the buffer contains a "{kind}" marker'))
def buffer_contains_marker(call, kind):
    captured(call, 1)
    assert [e["kind"] for e in call("serial_read")["lines"]] == [kind]


@then("capture resumes when the port reappears")
def capture_resumes(call, console, replugged):
    console.symlink_to(replugged.port)
    # Lines printed before the port is reopened are lost, as on a real board.
    deadline = time.monotonic() + 5
    while not call("serial_read", cursor=1)["lines"]:
        assert time.monotonic() < deadline
        replugged.print("back\n")
        time.sleep(0.1)
    assert call("serial_read", cursor=1)["lines"][0]["text"] == "back"


@then("the result has truncated true")
def result_truncated(outcome):
    assert outcome["result"]["truncated"] is True


@then(parsers.parse("returned lines start at cursor {cursor:d}"))
def lines_start_at(outcome, cursor):
    assert outcome["result"]["lines"][0]["cursor"] == cursor
    assert outcome["result"]["lines"][0]["text"] == f"line {cursor}"


@then(parsers.parse('"serial_events" returns a "{event}" event at that line'))
def events_at_that_line(call, outcome, event):
    found = call("serial_events")["events"]
    assert [(e["cursor"], e["event"]) for e in found] == [(1, "boot"), (outcome["line"], event)]
