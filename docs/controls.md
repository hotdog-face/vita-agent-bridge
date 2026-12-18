# Controls for local MCP clients

Use a client that can launch a [stdio server](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).
The Python process uses the standard library and runs on demand. It talks
directly to the console on a trusted LAN. Keep port 1348 private. Anyone with
the token can also use the existing file and system tools.

Keep `cli/` and `mcp/` together. Set `VITA_HOST` to the console's address and
`VITA_TOKEN_FILE` to the absolute path of your local token file in the server
environment. The default file is `~/.vita-agent-token`. An existing
`VITA_TOKEN` overrides the file. See the [README](../README.md#MCP-server)
for a sample configuration. Some clients use different configuration keys.

| Host | Example command | Single argument |
| --- | --- | --- |
| Windows | `python` | `C:/vita-agent-bridge/mcp/vita_mcp.py` |
| macOS or Linux | `python3` | `/path/to/vita-agent-bridge/mcp/vita_mcp.py` |

Use the full path of a current Python 3 interpreter if your client cannot find
it. Clients that render MCP images can display screenshots inline.

## Check the live bridge

Call `vita_status`, `vita_capabilities` and `vita_screenshot` before moving the UI.
The first two calls check connectivity and protocol support. A success reply
does not guarantee that the current app handles a particular input.

| Console setup | Available controls |
| --- | --- |
| Running 1.1 user module | Buttons, chords, sticks, taps, swipes, screen waits, screenshots and sequences |
| Module advertising `pad` | Also hold buttons and sticks during the same interval |
| Module offline or authentication failed | Resolve connectivity or credentials before sending inputs |

For combined input on a working 1.1 system, back up the loaded
`ur0:data/vita-agent-bridge/vabridge.suprx`, build from this source with
VitaSDK (see [Install](../README.md#install)) and replace only that user module.
Reboot and check that `combined_buttons_and_sticks` is true. The original 1.1
prebuilt files predate this feature. Keep the known-working kernel and taiHEN
configuration. To roll back, restore the saved user module and reboot.

Firmware and plugin loading determine whether the bridge can start after
reboot. The probe does not identify a console model or jailbreak. The original
project targets PCH-2000 on 3.65 Ensō. Combined input was exercised on one
3.60 handheld with an existing firmware-specific kernel build and a separate
free-space fix. This change contains neither of those adaptations. PS TV and
other hardware/firmware combinations need separate verification.

## Examples

Arguments for `vita_sequence` to move down once in a menu and see the result:

```json
{
  "actions": [
    {"button": "down"},
    {"wait_for_screen_change": true, "min_change_percent": 0.25, "timeout_ms": 4000}
  ],
  "request_id": "menu-001"
}
```

Arguments for `vita_stick` to hold L while moving left for 200 ms:

```json
{"button": "l", "lx": 0, "hold_ms": 200, "return_screenshot": true}
```

The equivalent CLI command is `python3 cli/vita.py pad l 0 128 128 128 200`.
Use `python3 cli/vita.py caps` to see the raw extension list.

Each sequence step accepts exactly one of these forms.

| Example | Effect |
| --- | --- |
| `{"button":"L+cross","hold_ms":100}` | Hold both buttons at once. Commas also work. Avoid long PS holds, which may close the app. |
| `{"lx":0,"ry":255}` | Move the left stick left and the right stick down. Axes run from 0 to 255. Omitted axes are neutral (128). Add `button` for combined input. |
| `{"x":480,"y":272}` | Tap the center. Always use 960×544 input coordinates even for half-size screenshots. |
| `{"x1":480,"y1":400,"x2":480,"y2":120,"ms":400}` | Swipe up. |
| `{"wait_ms":250}` | Pause for 1 to 10000 ms. |
| `{"wait_for_screen_change":true}` | Compare with the screen before the preceding input, even across a pause. Without a preceding input, start with the current screen. |

Buttons and sticks default to 100 ms, taps to 120 ms and swipes to 400 ms.
The range is 16 to 10000 ms. Plans allow 1 to 32 actions and at most
30 seconds of requested durations, including waits and the final settle delay.
Network time, processing and release gaps can increase wall-clock time.
The server checks the whole plan before sending the first input. An error
stops subsequent steps. Earlier steps stay in effect.

`vita_wait_for_change` watches from the current screen. Use a sequence for
fast changes that may finish before a second tool call. Defaults are 5000 ms
and 1% changed pixels. A pixel counts if any RGB channel changes by at least
24. Small highlights may need a lower threshold. Clocks and animations can
trigger a wait, so inspect the image before assuming a menu is ready.

Sequences and standalone waits return a half-size PNG by default.
Set `return_screenshot` to override this on those tools or to request one
with `vita_press`, `vita_stick`, `vita_tap` or `vita_swipe`. For input calls,
`settle_ms` controls the final delay (default 150). Use 0 after a change step
to return the frame that triggered the wait.

## Interrupted connections

Status, battery, free space, capability probes and screenshots can retry
transient transport failures up to twice. Inputs are never replayed
automatically. If an acknowledgement is lost, inspect the screen before
continuing. A screenshot failure can follow a successful input.

Use a fresh `request_id` for each intended action or sequence. Repeating the
same call with the same ID returns the previous text result, including errors.
Different arguments with the same ID are rejected. Only the last 128 IDs
survive in one running server process. Restarting or switching servers clears
that protection. Receipts store no images.

## Verify locally

Run `python -m unittest discover -s tests -v` from the repository root
(use `python3` where appropriate). The tests use mocks and a loopback TCP
fixture. They need no token or physical console. For a live check, open a
non-destructive menu, compare a screenshot before and after a single movement,
then repeat the same request ID and verify that the cursor stays put.
