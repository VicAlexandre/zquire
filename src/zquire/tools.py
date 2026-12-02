from collections.abc import Callable
from dataclasses import dataclass

import jsonschema

from zquire.core import profiles
from zquire.core.build import LOG_LINES, build, build_log
from zquire.core.context import Context
from zquire.core.flash import EXCERPT_LINES, flash
from zquire.core.queries import devicetree_node, kconfig_symbol
from zquire.core.runtime_stats import STACK_RISK_PERCENT, runtime_stats
from zquire.core.serial import (
    DEFAULT_BAUD,
    DEFAULT_LIMIT,
    DEFAULT_WAIT_S,
    serial_close,
    serial_events,
    serial_open,
    serial_read,
    serial_wait,
    serial_write,
)
from zquire.core.serial_buffer import DEFAULT_CAPACITY
from zquire.core.status import status
from zquire.core.twister import DEFAULT_TIMEOUT_S as TWISTER_TIMEOUT_S
from zquire.core.twister import EXCERPT_LINES as TWISTER_EXCERPT_LINES
from zquire.core.twister import LOG_LINES as TWISTER_LOG_LINES
from zquire.core.twister import twister
from zquire.errors import ZquireError


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    output_schema: dict
    handler: Callable[..., dict]
    needs_workspace: bool = True


def invoke(tool: Tool, arguments: dict, context: Context) -> dict:
    if tool.needs_workspace and context.workspace is None:
        raise ZquireError(
            "NO_WORKSPACE",
            "No west workspace was found.",
            "Run `west init`, or pass --workspace with the path of a west workspace.",
        )
    try:
        jsonschema.validate(arguments, tool.input_schema)
    except jsonschema.ValidationError as error:
        raise ZquireError("INVALID_ARGUMENT", f"{error.json_path}: {error.message}") from error
    result = tool.handler(context, **arguments)
    jsonschema.validate(result, tool.output_schema)
    return result


_STRING_OR_NULL = {"type": ["string", "null"]}
_INTEGER_OR_NULL = {"type": ["integer", "null"]}
_NUMBER_OR_NULL = {"type": ["number", "null"]}

_STATUS_OUTPUT = {
    "type": "object",
    "properties": {
        "zquire_version": {"type": "string"},
        "sdk_version": _STRING_OR_NULL,
        "workspace": {
            "type": ["object", "null"],
            "properties": {
                "root": {"type": "string"},
                "manifest_path": {"type": "string"},
                "manifest_repository": {"type": "string"},
                "zephyr_base": _STRING_OR_NULL,
                "zephyr_version": _STRING_OR_NULL,
                "topology": {"enum": ["T1", "T2", "T3", "unknown"]},
                "topology_evidence": {"type": "array", "items": {"type": "string"}},
                "application_candidates": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The first 10, unless all_candidates is true.",
                },
                "application_candidate_count": {"type": "integer"},
                "default_application": _STRING_OR_NULL,
                "active_profile": _STRING_OR_NULL,
            },
            "required": [
                "root",
                "manifest_path",
                "manifest_repository",
                "zephyr_base",
                "zephyr_version",
                "topology",
                "topology_evidence",
                "application_candidates",
                "application_candidate_count",
                "default_application",
                "active_profile",
            ],
        },
        "warnings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"code": {"type": "string"}, "message": {"type": "string"}},
                "required": ["code", "message"],
            },
        },
    },
    "required": ["zquire_version", "sdk_version", "workspace", "warnings"],
}

_STRINGS = {"type": "array", "items": {"type": "string"}}

_SETTINGS = {
    "application": {
        "type": "string",
        "description": "Application directory, relative to the workspace root.",
    },
    "board": {"type": "string", "description": "Board target, e.g. nrf52840dk/nrf52840."},
    "build_dir": {
        "type": "string",
        "description": "Build directory, relative to the workspace root.",
    },
    "pristine": {"enum": ["auto", "always", "never"]},
    "cmake_args": _STRINGS,
    "conf_files": {
        **_STRINGS,
        "description": "Extra Kconfig fragments (EXTRA_CONF_FILE), relative to the application.",
    },
    "overlays": {
        **_STRINGS,
        "description": "Devicetree overlays (EXTRA_DTC_OVERLAY_FILE), relative to the application.",
    },
    "snippets": _STRINGS,
    "shields": _STRINGS,
    "console_port": {
        "type": "string",
        "description": (
            "The board's console, like /dev/ttyACM0, opened by serial_open when no port is "
            "given. An empty string clears it."
        ),
    },
}

_PROFILE = {
    "type": "object",
    "properties": {"name": {"type": "string"}, **_SETTINGS},
    "required": ["name", *(key for key in _SETTINGS if key != "console_port")],
}

_NAME = {"name": {"type": "string"}}

_LAST_BUILD = {
    "type": ["object", "null"],
    "properties": {
        "status": {"enum": ["success", "failure"]},
        "time": {"type": "string", "description": "When the build finished, ISO 8601 UTC."},
        "duration_s": {"type": "number"},
        "build_dir": {"type": "string"},
    },
    "required": ["status", "time", "duration_s", "build_dir"],
}

_DIAGNOSTIC = {
    "type": "object",
    "properties": {
        "severity": {"enum": ["error", "warning"]},
        "category": {
            "enum": [
                "compiler",
                "linker",
                "kconfig",
                "devicetree",
                "cmake",
                "memory_overflow",
                "toolchain",
                "unknown",
            ]
        },
        "message": {"type": "string"},
        "file": {
            "type": "string",
            "description": "Relative to the workspace root when inside it, else absolute.",
        },
        "line": {"type": "integer"},
        "column": {"type": "integer"},
        "hint": {"type": "string"},
        "count": {"type": "integer", "description": "How many times the diagnostic repeated."},
        "region": {"type": "string"},
        "overflow_bytes": {"type": "integer"},
        "log_excerpt": {"type": "string", "description": "The last lines of the build output."},
    },
    "required": ["severity", "category", "message", "count"],
}

_MEMORY_REGION = {
    "type": "object",
    "properties": {
        "region": {"type": "string"},
        "used": {"type": "integer", "description": "Bytes."},
        "total": {"type": "integer", "description": "Bytes."},
        "percent": {"type": "number"},
    },
    "required": ["region", "used", "total", "percent"],
}


def _input(properties: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _output(properties: dict, optional: tuple[str, ...] = ()) -> dict:
    required = [name for name in properties if name not in optional]
    return {"type": "object", "properties": properties, "required": required}


_WARNINGS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"code": {"type": "string"}, "message": {"type": "string"}},
        "required": ["code", "message"],
    },
}

_SERIAL_ENTRY = {
    "type": "object",
    "properties": {
        "cursor": {"type": "integer"},
        "time": {"type": "string", "description": "Host time it was captured, in UTC."},
        "kind": {
            "enum": ["rx", "tx", "flash", "disconnected"],
            "description": (
                "Received from or sent to the device, or a marker: the port was released for "
                "flashing, or disappeared."
            ),
        },
        "text": {"type": "string"},
        "invalid_utf8": {
            "type": "boolean",
            "description": "Whether invalid UTF-8 was replaced with U+FFFD.",
        },
        "event": {
            "enum": ["boot", "fatal_error", "assertion", "kernel_panic", None],
            "description": (
                "What a received line reports: a boot banner, fatal error, assertion failure or "
                "kernel panic. serial_events returns only these lines."
            ),
        },
        "log": {
            "type": ["object", "null"],
            "description": "A Zephyr log line's prefix, parsed. Null for other lines.",
            "properties": {
                "time": {
                    "type": ["string", "null"],
                    "description": "As the device printed it. Null when it prints none.",
                },
                "level": {"enum": ["err", "wrn", "inf", "dbg"]},
                "module": {"type": "string"},
            },
            "required": ["time", "level", "module"],
        },
    },
    "required": ["cursor", "time", "kind", "text", "invalid_utf8", "event", "log"],
}

_TRUNCATED = {
    "type": "boolean",
    "description": (
        "Whether the buffer dropped lines after the cursor, to stay within buffer_lines, "
        "before they were read. Reaching limit does not set it."
    ),
}

_SERIAL_LIMIT = {
    "limit": {
        "type": "integer",
        "minimum": 1,
        "description": f"Most lines to return. Default {DEFAULT_LIMIT}.",
    }
}

_SERIAL_TIMEOUT = {
    "timeout_s": {
        "type": "number",
        "minimum": 0,
        "maximum": 600,
        "description": (
            f"Default {DEFAULT_WAIT_S}. MCP clients may move a call longer than about 2 minutes "
            "to the background, so wait again from next_cursor instead of waiting longer."
        ),
    }
}

_LOG_FILTERS = {
    "level": {
        "enum": ["err", "wrn", "inf", "dbg"],
        "description": "Only log lines at this level or more severe.",
    },
    "module": {"type": "string", "description": "Only log lines from this log module."},
}

_SERIAL_CURSOR = {
    "cursor": {"type": "integer", "minimum": 0, "description": "Default 0."},
}

_NEXT_CURSOR = {
    "type": "integer",
    "description": "Pass as cursor to continue after the lines returned.",
}

_SERIAL_WAIT_OUTPUT = {
    "status": {
        "enum": ["matched", "timeout", "elapsed", "closed"],
        "description": (
            "elapsed when there was no pattern to match; closed if serial_close was called "
            "while waiting."
        ),
    },
    "line": {**_SERIAL_ENTRY, "type": ["object", "null"]},
    "lines": {
        "type": "array",
        "items": _SERIAL_ENTRY,
        "description": (
            "Lines captured while waiting: on a match, the last ones before it; otherwise "
            "the first ones, and next_cursor resumes after them."
        ),
    },
    "next_cursor": _NEXT_CURSOR,
    "truncated": _TRUNCATED,
}

TOOLS = {
    tool.name: tool
    for tool in [
        Tool(
            name="status",
            description=(
                "Report zquire's version, the SDK version and the west workspace: root, "
                "manifest, Zephyr base and version, topology and application candidates."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "all_candidates": {
                        "type": "boolean",
                        "description": "List every application candidate, not just the first 10.",
                    }
                },
                "additionalProperties": False,
            },
            output_schema=_STATUS_OUTPUT,
            handler=status,
            needs_workspace=False,
        ),
        Tool(
            name="profile_list",
            description=(
                "List the build profiles, their settings, which one is active, how each was "
                "last built and whether that build is stale."
            ),
            input_schema=_input({}, []),
            output_schema=_output(
                {
                    "profiles": {
                        "type": "array",
                        "items": {
                            **_PROFILE,
                            "properties": {
                                **_PROFILE["properties"],
                                "active": {"type": "boolean"},
                                "last_build": _LAST_BUILD,
                                "stale": {
                                    "type": ["boolean", "null"],
                                    "description": (
                                        "Whether the application, the profile's fragments or "
                                        "overlays, its settings or the zephyr checkout changed "
                                        "since its last successful build. Null if it never "
                                        "built successfully."
                                    ),
                                },
                            },
                            "required": [*_PROFILE["required"], "active", "last_build", "stale"],
                        },
                    }
                }
            ),
            handler=profiles.list_profiles,
        ),
        Tool(
            name="profile_create",
            description=(
                "Create a named build profile. Without application or board, uses the "
                "workspace's single default application and `west config build.board`, "
                "and reports which defaults it applied."
            ),
            input_schema=_input(
                {
                    **_NAME,
                    "from": {"type": "string", "description": "Profile to copy settings from."},
                    **_SETTINGS,
                },
                ["name"],
            ),
            output_schema=_output(
                {
                    "profile": _PROFILE,
                    "defaults_applied": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "setting": {"type": "string"},
                                "source": {"type": "string"},
                                "level": {"type": "string"},
                            },
                            "required": ["setting", "source"],
                        },
                    },
                }
            ),
            handler=profiles.create,
        ),
        Tool(
            name="profile_update",
            description="Change settings of an existing build profile.",
            input_schema=_input({**_NAME, **_SETTINGS}, ["name"]),
            output_schema=_output({"profile": _PROFILE}),
            handler=profiles.update,
        ),
        Tool(
            name="profile_delete",
            description=(
                "Delete a build profile. Its build directory is kept unless remove_build_dir "
                "is true. The active profile cannot be deleted."
            ),
            input_schema=_input({**_NAME, "remove_build_dir": {"type": "boolean"}}, ["name"]),
            output_schema=_output(
                {"deleted": {"type": "string"}, "build_dir_removed": {"type": "boolean"}}
            ),
            handler=profiles.delete,
        ),
        Tool(
            name="profile_activate",
            description="Make a build profile the default for every tool. Does not rebuild.",
            input_schema=_input(_NAME, ["name"]),
            output_schema=_output({"active_profile": {"type": "string"}}),
            handler=profiles.activate,
        ),
        Tool(
            name="build",
            description=(
                "Run `west build` for the active profile, or the profile named. Returns status, "
                "duration, classified diagnostics, flash and RAM usage per region and the path "
                "of the full log. With no profile at all, application and board create and "
                "activate the 'default' profile."
            ),
            input_schema=_input(
                {
                    "profile": {"type": "string", "description": "Profile to build instead."},
                    "pristine": {
                        **_SETTINGS["pristine"],
                        "description": "Override the profile's pristine setting for this build.",
                    },
                    "application": _SETTINGS["application"],
                    "board": _SETTINGS["board"],
                },
                [],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "profile_created": {"type": "boolean"},
                    "status": {"enum": ["success", "failure"]},
                    "duration_s": {"type": "number"},
                    "build_dir": {"type": "string"},
                    "log_path": {
                        "type": "string",
                        "description": "Full build log, relative to the workspace root.",
                    },
                    "diagnostics": {"type": "array", "items": _DIAGNOSTIC},
                    "memory": {"type": "array", "items": _MEMORY_REGION},
                }
            ),
            handler=build,
        ),
        Tool(
            name="build_log",
            description=(
                "Read part of a profile's latest build log: its last line_count lines, or "
                "line_count lines from start_line. Defaults to the active profile."
            ),
            input_schema=_input(
                {
                    "profile": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1, "description": "1-based."},
                    "line_count": {
                        "type": "integer",
                        "minimum": 1,
                        "description": f"Defaults to {LOG_LINES}.",
                    },
                },
                [],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "log_path": {"type": "string"},
                    "total_lines": {"type": "integer"},
                    "first_line": {"type": "integer"},
                    "last_line": {"type": "integer"},
                    "text": {"type": "string"},
                    "truncated": {
                        "type": "boolean",
                        "description": "Whether lines were left out to keep the result small.",
                    },
                }
            ),
            handler=build_log,
        ),
        Tool(
            name="flash",
            description=(
                "Flash the last successful build of the active or named profile with west flash, "
                "without rebuilding. Warns when the build is stale."
            ),
            input_schema=_input(
                {
                    "profile": {"type": "string"},
                    "runner": {"type": "string", "description": "Overrides the board's default."},
                    "require_fresh": {
                        "type": "boolean",
                        "description": "Fail with STALE_BUILD instead of flashing a stale build.",
                    },
                },
                [],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "status": {"enum": ["success", "failure"]},
                    "runner": _STRING_OR_NULL,
                    "duration_s": {"type": "number"},
                    "build_dir": {"type": "string"},
                    "log_path": {"type": "string"},
                    "log_excerpt": {
                        "type": "string",
                        "description": f"The log's last {EXCERPT_LINES} lines.",
                    },
                    "warnings": _WARNINGS,
                }
            ),
            handler=flash,
        ),
        Tool(
            name="twister",
            description=(
                "Run Twister on test paths or scenario names for the active profile's board or a "
                "given platform, optionally on attached hardware. Returns suite counts, failed "
                "cases with log excerpts, and build failures as build diagnostics."
            ),
            input_schema=_input(
                {
                    "paths": {
                        **_STRINGS,
                        "minItems": 1,
                        "description": "Test directories, relative to the workspace root.",
                    },
                    "scenarios": {
                        **_STRINGS,
                        "minItems": 1,
                        "description": "Scenario names, as in testcase.yaml.",
                    },
                    "platform": {
                        "type": "string",
                        "description": "Defaults to the active profile's board.",
                    },
                    "device_testing": {
                        "type": "boolean",
                        "description": "Flash and run the tests on an attached board.",
                    },
                    "device_serial": {
                        "type": "string",
                        "description": "The board's console port. Defaults to the serial "
                        "capture's port, else the active profile's console_port, else the only "
                        "USB serial port. A capture on it is "
                        "paused during the run.",
                    },
                    "timeout_s": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": f"Stop Twister after this long and return what finished. "
                        f"Default {TWISTER_TIMEOUT_S}.",
                    },
                },
                [],
            ),
            output_schema=_output(
                {
                    "status": {"enum": ["success", "failure", "timeout"]},
                    "platform": {"type": "string"},
                    "duration_s": {"type": "number"},
                    "counts": {
                        "type": "object",
                        "description": "Test suites by result. Filtered suites are not counted.",
                        "properties": {
                            key: {"type": "integer"}
                            for key in ("passed", "failed", "error", "skipped", "built_only")
                        },
                        "required": ["passed", "failed", "error", "skipped", "built_only"],
                    },
                    "failures": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "suite": {"type": "string"},
                                "case": {
                                    **_STRING_OR_NULL,
                                    "description": "Null when the suite failed outside any case.",
                                },
                                "status": {"enum": ["failed", "error"]},
                                "reason": _STRING_OR_NULL,
                                "log_excerpt": {
                                    "type": "string",
                                    "description": f"At most {TWISTER_EXCERPT_LINES} lines, "
                                    "ending at the failure.",
                                },
                            },
                            "required": ["suite", "case", "status", "reason", "log_excerpt"],
                        },
                    },
                    "build_failures": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "suite": {"type": "string"},
                                "reason": {"type": "string"},
                                "diagnostics": {"type": "array", "items": _DIAGNOSTIC},
                            },
                            "required": ["suite", "reason", "diagnostics"],
                        },
                    },
                    "output_dir": {"type": "string"},
                    "report_path": {
                        **_STRING_OR_NULL,
                        "description": "Twister's JSON report. Null when it wrote none.",
                    },
                    "log_path": {"type": "string"},
                    "log_excerpt": {
                        **_STRING_OR_NULL,
                        "description": f"The log's last {TWISTER_LOG_LINES} lines, when Twister "
                        "wrote no report.",
                    },
                    "warnings": _WARNINGS,
                }
            ),
            handler=twister,
        ),
        Tool(
            name="runtime_stats",
            description=(
                "Read the running board's threads and heaps once with ZView, through its debug "
                "probe, for the active or named profile's build. Flags threads whose stack "
                "watermark reaches the stack risk threshold."
            ),
            input_schema=_input(
                {
                    "profile": {"type": "string"},
                    "runner": {
                        "type": "string",
                        "description": "ZView's runner: jlink, pyocd, nrfutil or gdb. Defaults "
                        "to the board's flash runner.",
                    },
                    "runner_target": {
                        "type": "string",
                        "description": "The MCU as the runner names it. Defaults to the one the "
                        "board passes the runner.",
                    },
                    "stack_risk_percent": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 100,
                        "description": f"Default {STACK_RISK_PERCENT}.",
                    },
                    "include": {
                        "enum": ["threads", "heaps", "both"],
                        "description": "The sections to return. Default both.",
                    },
                    "threads": {
                        **_STRINGS,
                        "minItems": 1,
                        "description": "Return only the threads with these names.",
                    },
                    "heaps": {
                        **_STRINGS,
                        "minItems": 1,
                        "description": "Return only the heaps with these names.",
                    },
                },
                [],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "runner": _STRING_OR_NULL,
                    "runner_target": _STRING_OR_NULL,
                    "threads": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "priority": _INTEGER_OR_NULL,
                                "state": {
                                    "enum": [
                                        "ready",
                                        "pending",
                                        "sleeping",
                                        "suspending",
                                        "suspended",
                                        "aborting",
                                        "dead",
                                        None,
                                    ]
                                },
                                "stack_size": _INTEGER_OR_NULL,
                                "stack_used": {
                                    **_INTEGER_OR_NULL,
                                    "description": "The most bytes of its stack ever used.",
                                },
                                "watermark_percent": _NUMBER_OR_NULL,
                                "cpu_percent": {
                                    **_NUMBER_OR_NULL,
                                    "description": "Its share of all CPU time, idle included. "
                                    "Null without CONFIG_THREAD_RUNTIME_STATS.",
                                },
                                "flags": {"type": "array", "items": {"enum": ["stack_risk"]}},
                            },
                            "required": [
                                "name",
                                "priority",
                                "state",
                                "stack_size",
                                "stack_used",
                                "watermark_percent",
                                "cpu_percent",
                                "flags",
                            ],
                        },
                    },
                    "heaps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "size": {"type": "integer"},
                                "used": {"type": "integer"},
                                "free": {"type": "integer"},
                                "max_used": _INTEGER_OR_NULL,
                            },
                            "required": ["name", "size", "used", "free", "max_used"],
                        },
                    },
                    "not_found": {
                        **_STRINGS,
                        "description": "Requested thread and heap names the board has none of.",
                    },
                    "log_path": {"type": "string"},
                    "warnings": _WARNINGS,
                },
                optional=("threads", "heaps"),
            ),
            handler=runtime_stats,
        ),
        Tool(
            name="kconfig_symbol",
            description=(
                "Look up a Kconfig symbol in a profile's build: its type, value, whether it is "
                "set, and the dependencies keeping it off. Defaults to the active profile."
            ),
            input_schema=_input(
                {
                    "symbol": {"type": "string", "description": "With or without CONFIG_."},
                    "profile": {"type": "string"},
                },
                ["symbol"],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "name": {"type": "string"},
                    "type": {"type": "string"},
                    "value": {"type": "string"},
                    "set": {"type": "boolean", "description": "Whether .config sets it."},
                    "unmet_dependencies": {
                        **_STRINGS,
                        "description": "Empty unless the symbol's dependencies are unmet.",
                    },
                }
            ),
            handler=kconfig_symbol,
        ),
        Tool(
            name="devicetree_node",
            description=(
                "Look up a devicetree node in a profile's build by label or path: its status, "
                "compatible and properties. Defaults to the active profile."
            ),
            input_schema=_input(
                {
                    "node": {
                        "type": "string",
                        "description": "A label, like 'i2c0', or a path, like '/soc/i2c@40003000'.",
                    },
                    "profile": {"type": "string"},
                },
                ["node"],
            ),
            output_schema=_output(
                {
                    "profile": {"type": "string"},
                    "path": {"type": "string"},
                    "labels": _STRINGS,
                    "status": {"type": "string"},
                    "compatible": _STRINGS,
                    "properties": {
                        "type": "object",
                        "additionalProperties": {"type": ["string", "boolean"]},
                        "description": "Values as written in zephyr.dts; true for empty ones.",
                    },
                }
            ),
            handler=devicetree_node,
        ),
        Tool(
            name="serial_open",
            description=(
                "Open a serial capture on a port, else on the active profile's console_port, "
                "else on the only USB serial port. The capture keeps buffering lines until "
                "serial_close."
            ),
            input_schema=_input(
                {
                    "port": {
                        "type": "string",
                        "description": (
                            "Device, like /dev/ttyACM0. Default: the active profile's "
                            "console_port, else detected."
                        ),
                    },
                    "baud": {
                        "type": "integer",
                        "minimum": 1,
                        "description": f"Default {DEFAULT_BAUD}.",
                    },
                    "buffer_lines": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            f"Most lines kept, dropping the oldest. Default {DEFAULT_CAPACITY}."
                        ),
                    },
                },
                [],
            ),
            output_schema=_output(
                {
                    "port": {"type": "string"},
                    "baud": {"type": "integer"},
                    "buffer_lines": {"type": "integer"},
                    "detected": {"type": "boolean"},
                    "already_open": {
                        "type": "boolean",
                        "description": "Whether the capture was already open, and kept.",
                    },
                    "next_cursor": _NEXT_CURSOR,
                }
            ),
            handler=serial_open,
        ),
        Tool(
            name="serial_read",
            description=(
                "Read captured lines after a cursor, optionally only those matching a regex or "
                "a log level and module. The cursor still advances past lines the filters leave "
                "out. A line's event tags boots and faults, and truncated means the buffer "
                "dropped lines before you read them."
            ),
            input_schema=_input(
                {
                    **_SERIAL_CURSOR,
                    **_SERIAL_LIMIT,
                    "filter": {"type": "string", "description": "Python regex to search for."},
                    "context_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "With filter, also return this many lines before and after each "
                            "match, as grep -C does. Default 0."
                        ),
                    },
                    **_LOG_FILTERS,
                },
                [],
            ),
            output_schema=_output(
                {
                    "lines": {"type": "array", "items": _SERIAL_ENTRY},
                    "next_cursor": _NEXT_CURSOR,
                    "truncated": _TRUNCATED,
                }
            ),
            handler=serial_read,
        ),
        Tool(
            name="serial_events",
            description=(
                "Return the captured lines tagged with a Zephyr event after a cursor: boot "
                "banners, fatal errors, assertion failures and kernel panics."
            ),
            input_schema=_input({**_SERIAL_CURSOR, **_SERIAL_LIMIT, **_LOG_FILTERS}, []),
            output_schema=_output(
                {
                    "events": {"type": "array", "items": _SERIAL_ENTRY},
                    "next_cursor": _NEXT_CURSOR,
                    "truncated": _TRUNCATED,
                }
            ),
            handler=serial_events,
        ),
        Tool(
            name="serial_wait",
            description=(
                "Wait for the device to print a line matching a regex after a cursor, or until "
                "the timeout, and return the lines captured meanwhile. Without a pattern, wait "
                "out the timeout. To catch the reply to serial_write, pass the cursor it "
                "returned, or use serial_write's expect."
            ),
            input_schema=_input(
                {
                    "pattern": {
                        "type": "string",
                        "description": (
                            "Python regex to search for. Without one, waits out the timeout "
                            "and returns what came in."
                        ),
                    },
                    **_SERIAL_TIMEOUT,
                    "cursor": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Default: the end of the buffer, so a line that arrived before the "
                            "call is missed."
                        ),
                    },
                    **_SERIAL_LIMIT,
                    **_LOG_FILTERS,
                },
                [],
            ),
            output_schema=_output(_SERIAL_WAIT_OUTPUT),
            handler=serial_wait,
        ),
        Tool(
            name="serial_write",
            description=(
                "Send text to the device, followed by a line ending, and record it. With "
                "expect, then wait as serial_wait does for the reply, skipping the device's "
                "echo of the text."
            ),
            input_schema=_input(
                {
                    "text": {"type": "string"},
                    "line_ending": {"type": "string", "description": "Default \\r\\n."},
                    "expect": {
                        "type": "string",
                        "description": "Python regex the reply must match.",
                    },
                    **_SERIAL_TIMEOUT,
                    **_SERIAL_LIMIT,
                },
                ["text"],
            ),
            output_schema=_output(
                {
                    "cursor": {
                        "type": "integer",
                        "description": (
                            "Of the tx entry recorded. Pass it to serial_wait to wait for "
                            "the reply."
                        ),
                    },
                    "sent": {"type": "string"},
                    **_SERIAL_WAIT_OUTPUT,
                },
                optional=tuple(_SERIAL_WAIT_OUTPUT),
            ),
            handler=serial_write,
        ),
        Tool(
            name="serial_close",
            description="Close the serial capture and release its port.",
            input_schema=_input({}, []),
            output_schema=_output(
                {"closed": {"type": "boolean", "description": "False if none was open."}}
            ),
            handler=serial_close,
        ),
    ]
}
