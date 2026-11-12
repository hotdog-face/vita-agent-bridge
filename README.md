# vita-agent-bridge

**See and control a PS Vita over the network, and let an AI agent do it.**

A kernel plugin plus a TCP service that lives *inside* SceShell. It captures the
screen, injects buttons and touch, launches apps, reads files and can cold-reset
the console, and manages files on the card. A CLI drives it from a terminal; an MCP server hands the same
abilities to any agent that speaks MCP (Claude Desktop, Claude Code, and others).

```
$ vita.py shot screen.png     # look
$ vita.py tap 654 444         # act
$ vita.py shot screen.png     # look again
```

That loop is the whole point. With screenshots in the loop an agent can work the
console on its own: install homebrew, walk a menu, verify your app booted, dig a
log off the card.

## Why not vitacompanion?

[vitacompanion](https://github.com/devnoname120/vitacompanion) already gives you
FTP, app launching and input injection, and it is excellent. This adds the parts
it does not have:

| | vitacompanion | vita-agent-bridge |
|---|---|---|
| Buttons / analog / touch | yes | yes |
| **Screen capture** | no | **yes, both planes, full or half res** |
| Survives a game launching | background app, gets evicted | **lives in SceShell** |
| Recover a wedged shell | – | **`reboot` from inside the shell** |
| Files while a game runs | FTP dies with the app | **read, write, copy, move, delete, hash over the same socket** |
| Checked transfers | – | **every upload SHA-256 verified on the console** |
| Downloads on the console | – | `fetch` a URL straight to the card |
| Free space, battery | – | `df`, `battery` |
| Agent integration | – | **MCP server included** |

If you only need to push files and launch things, use vitacompanion. If you want
something to *watch the screen and react*, that is this.

## What you can build with it

- **Automated testing on real hardware.** Boot your homebrew, press through a
  menu, screenshot, compare against a reference. No capture card.
- **Remote debugging.** Pull logs and crash dumps off the card while the app is
  still running.
- **Agent-driven setup.** Point an LLM at a fresh console and let it install and
  configure homebrew, checking its own work from the screen.

## Install

Requires HENkaku Ensō (tested on 3.65) and taiHEN.

1. Grab `vakern.skprx` and `vabridge.suprx` from Releases, or build them
   (VitaSDK, then `cmake -S . -B build && cmake --build build`).
2. On the console, create `ur0:data/vita-agent-bridge/` and copy both modules in.
3. Make a token, 64 hex characters, unique to your console:
   ```sh
   python3 -c "import secrets; print(secrets.token_hex(32))" > token.txt
   ```
   Copy `token.txt` to `ur0:data/vita-agent-bridge/token.txt`, and keep the same
   value on your computer at `~/.vita-agent-token`.
   **No token file, no open port.** The service fails closed on purpose.
4. Add the kernel plugin to `ur0:tai/config.txt`:
   ```
   *KERNEL
   ur0:tai/vakern.skprx
   ```
   (or keep it in `ur0:data/vita-agent-bridge/` and load it at runtime from your
   own app with `taiLoadStartKernelModule`).
5. Reboot. `vakern` injects the bridge into SceShell and it listens on **1348**.

```sh
export VITA_HOST=192.168.1.50
python3 cli/vita.py status
```

## MCP server

```sh
claude mcp add --scope user vita -- python3 /path/to/vita-agent-bridge/mcp/vita_mcp.py
```

Version 2 works hands-free across several consoles:

- **Consoles by name, not address:** copy `mcp/consoles.example.json` to
  `mcp/consoles.json` and give each console its Wi-Fi MAC. The server scans the
  subnet (`VITA_SUBNET`, default `192.168.1`) for the bridge and matches by
  MAC, so a new DHCP address changes nothing. `"protected": true` makes a
  console look-only.
- **`vita_status`** says, for every console, whether it answers, what is in
  front and the battery. When a console can't be reached, it explains why
  (asleep or off the network, or on the network with the bridge not started).
- **`vita_install`** updates an installed app from a VPK over the bridge.
  It backs up `ux0:app/<ID>` first, checks every file and rolls back by
  itself on failure. **`vita_rollback`** restores a backup on demand.
  **`vita_changes`** logs what agents changed and how to undo it.
- **`vita_launch`** checks that the app is really in front, and launches
  again if the first launch only opened its LiveArea page.
- **`vita_tail`** and **`vita_crash_dumps`** read logs, and fetch crash dumps
  with a summary of which thread crashed and where.
- **`vita_guide`** returns recipes and rules for agents
  ([mcp/GUIDE.md](mcp/GUIDE.md)).

The token is read from `VITA_TOKEN`, from `VITA_TOKEN_FILE` /
`~/.vita-agent-token`, or from the macOS Keychain (`VITA_TOKEN_KEYCHAIN`).
Setting `VITA_HOST` still pins one console at one address. Standard library
only.

## Security, plainly

This opens a plaintext TCP port on a console that will, for anyone holding the
token: read any file, write and delete files, press any button, launch anything,
and reboot. There is no encryption and no rate limiting.

- Trusted LAN only. **Never** port-forward 1348.
- The token is compared in full before any command runs, and it is read from
  your console's own file rather than compiled in, so no two installs share one.
- Writes are fenced in by the bridge itself, not by the client: only the user
  partitions (ux0, ur0, uma0, imc0, grw0, xmc0), never anything under `tai/`
  (a bad `config.txt` stops the console booting), never a device root, a
  top-level folder like `ux0:app`, or the bridge's own token folder. Every
  upload lands as `.part` and is renamed only once complete and hashed.
- `fetch` checks certificates and never turns that off: doing so is
  process-wide and would weaken the system shell's own HTTPS.
- If that trade is not right for you, do not install it.

## Known quirks (learned the hard way)

- The system shell ignores injected buttons, everything except PS. Shell
  dialogs, LiveArea pages and Settings need **touch**.
- The console confirms with ○ in the shell but ✕ inside apps.
- Launching an app while another runs shows a "will close" dialog: tap 654,444,
  or use `launch TITLEID force` to close what is on screen first. `launch`
  already handles the lock screen and the LiveArea gate (right after an app
  exits, the first launch only opens its LiveArea page).
- A LiveArea "Start" button sometimes ignores synthetic taps. Nobody has got to
  the bottom of that one; a real finger works.
- The Vita sleeps when idle and takes Wi-Fi with it. `vita_keep_awake` /
  `vita.py awake 1` before long unattended work.
- Transfers top out around 2.2 MB/s on the Vita's Wi-Fi. Two run at once; a
  third is told `ERR busy` and the CLI retries. Three streams with large socket
  buffers once exhausted SceShell's network memory and dropped Wi-Fi for
  minutes, so the limits are deliberate.
- The console's TLS dates from 2018. Many modern HTTPS hosts (GitHub's CDN
  among them) refuse it, so `fetch` fails there: download on your machine and
  `put` it instead.
- A kernel module that exports syscalls cannot be unloaded. Each revision needs a
  new module and library name, which is why the names carry a number.

## How it fits together

```
your machine                     PS Vita
------------                     -------
vita.py / MCP server  --TCP 1348--> vabridge.suprx   (inside SceShell)
                                        |  syscalls
                                    vakern.skprx     (kernel)
                                        |
                          SceCtrl + SceTouch hooks, framebuffer, power
```

`vakern` hooks twelve `SceCtrl` entry points and four `ksceTouch` ones (the
ds4vita pattern), reads both display planes, and injects `vabridge` into SceShell
with `ksceKernelLoadStartModuleForPid`. The shell is the one process games never
evict. `vabridge` is just a TCP front end: every privileged action is a syscall,
so a mistake there kills a user process, not the kernel.

See [docs/protocol.md](docs/protocol.md) for the wire format.

## Credits and licence

MIT, see [LICENSE](LICENSE). The touch-hook approach follows
[ds4vita](https://github.com/xerpi/ds4vita); built with
[VitaSDK](https://vitasdk.org) and [taiHEN](https://github.com/yifanlu/taiHEN).

Developed against a PCH-2000 on 3.65 Ensō. Reports from other models and
firmwares are welcome.
