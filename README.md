# zquire

zquire gives an AI agent an edit → build → flash → observe → test loop for a Zephyr workspace. It runs as an MCP server for agents and as a CLI for you, and both return the same JSON.

![An agent, a developer or west calls zquire's tools; each tool runs west build, west flash, a serial capture, Twister or ZView, and four of them reach the board.](docs/architecture.svg)

## What your agent gets

- **Builds it can act on.** `build` runs `west build` and returns each diagnostic with its category, file, line and a hint, plus flash and RAM usage per region. The full log stays on disk for when the agent needs more.
- **A console that stays open.** `serial_open` starts a capture that keeps reading between calls, survives a flash or an unplugged board, and tags boots, asserts and fatal errors. Each Zephyr log line carries its level and module, so the agent asks for `level: wrn` from one module instead of writing a regex. `serial_write` can send a shell command and wait for its reply.
- **Test results with their cause.** `twister` returns failed cases with their own output, and reports a build failure the same way `build` does.
- **A view of the running firmware.** `runtime_stats` uses ZView to read each thread's stack watermark and CPU share, and each heap's usage, through the debug probe.
- **Build profiles.** A named profile holds the application, board, Kconfig fragments, overlays, snippets, shields and console port, so the agent switches targets without retyping them, and learns when a build is stale.

## Requirements

- Zephyr 4.4 or later, in a west workspace
- Python 3.10 or later, in the environment you run west from, with Zephyr's Python requirements installed
- Linux or macOS

## Install

### As a west project

Add zquire to your workspace's `west.yml`:

```yaml
manifest:
  projects:
    - name: zquire
      url: https://github.com/VicAlexandre/zquire
      revision: v0.1.3
      path: modules/tools/zquire
```

Then fetch it and install its Python dependencies:

```sh
west update zquire
west packages pip --install -m zquire
west zquire status
```

### As a pip package

zquire is not on PyPI yet. Install it from GitHub:

```sh
pip install git+https://github.com/VicAlexandre/zquire@v0.1.3
zquire status
```

Install it into the same environment as west, so zquire can run your workspace's `west build` and Twister.

## Connect an agent

zquire speaks MCP over stdio with `zquire serve`. For Claude Code, put this `.mcp.json` in your workspace's top directory:

```json
{
  "mcpServers": {
    "zquire": {
      "command": "zquire",
      "args": ["serve"]
    }
  }
}
```

If you installed zquire as a west project, use `"command": "west"` and `"args": ["zquire", "serve"]` instead.

zquire looks for the workspace from the directory it starts in, so start Claude Code inside the workspace. To pin it, put `"--workspace", "/path/to/topdir"` before `"serve"` in `args`. If `status` reports no workspace, that is the fix. Other MCP clients take the same command.

## Tools

| Tools | What they do |
|---|---|
| `status` | Report the workspace, its topology, the Zephyr and SDK versions, and the application candidates |
| `profile_list`, `profile_create`, `profile_update`, `profile_delete`, `profile_activate` | Manage named build profiles |
| `build`, `build_log` | Build a profile and read its log |
| `flash` | Flash a profile's last successful build, warning when it is stale |
| `serial_open`, `serial_read`, `serial_wait`, `serial_write`, `serial_events`, `serial_close` | Capture the board's console, search it, wait for a line, and send commands |
| `twister` | Run Twister on paths or scenarios, emulated or on the board |
| `runtime_stats` | Read thread and heap usage from the running firmware with ZView |
| `kconfig_symbol`, `devicetree_node` | Answer Kconfig and devicetree questions from the build |

## Use it from the shell

Every tool is a `zquire` subcommand that prints the JSON an agent would get:

```sh
zquire profile_create --name bench-1 --application app --board nrf52840dk/nrf52840
zquire build --profile bench-1
zquire serial_open --port /dev/ttyACM0
zquire serial_write --text "kernel version" --expect "Zephyr version"
```

`zquire <tool> --help` lists a tool's options. Options that take a list or an object take JSON, such as `--threads '["main"]'`.

## Design and development

- The architecture decision records in [`docs/adr`](docs/adr) explain how zquire runs each tool and why.
- Each requirement is a GitHub issue, such as WS-03 or SER-13, with its acceptance scenarios in Gherkin.
- `pytest` runs the suite. The scenarios run with pytest-bdd from [`tests/features`](tests/features).

## License

Apache License 2.0. See [LICENSE](LICENSE).
