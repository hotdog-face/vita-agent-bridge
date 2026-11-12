# Vita MCP: guide for agents

## Start here

1. Run `vita_status`. It lists every console in `consoles.json`: where each one
   is, whether the bridge answers, what is on screen and the battery.
2. Work in a loop: act, then take a `vita_screenshot` (`half=true` is enough
   for deciding what to do).
3. Pass `console=` when there is more than one console. Without it you get
   the console marked `default`.

## Rules

- **Protected consoles** (e.g. blue) are for looking only. The server refuses
  anything that writes, presses, launches, installs or reboots there. Don't
  try to get around this; ask the owner.
- **Never** change `tai/config.txt` or anything under `tai/`, or install
  kernel plugins, without the owner's OK. The bridge refuses writes under
  `tai/` anyway.
- Record what you did. Uploads, installs, deletes and reboots are logged
  (`vita_changes`).
- Back up before you overwrite. `vita_install` does this for you; for other
  files, use `vita_download_file` first.

## Finding a console

Consoles are matched by Wi-Fi MAC, so a new DHCP address doesn't matter.
`vita_status` reports one of three cases:

- **at <ip>**: the bridge answers and you can work.
- **"the bridge is not running"**: the console is on Wi-Fi, but nothing has
  started the bridge since it booted. Something on the console has to start
  it (see "Bridge at boot" below). Until that is set up, a person has to open
  VitaOS's developer build or Agent Recovery.
- **"not on the network"**: the console is asleep, has Wi-Fi off, or is
  switched off. **A Vita cannot be woken over Wi-Fi** (it has no
  wake-on-LAN), so a person has to press its power button. Ask the owner.

`vita_find` lists everything on the LAN with the bridge, Agent Recovery or
VitaShell FTP open, with its MAC and its name if it has one.

## Staying reachable

**Why consoles drop off (2026-11-11, red):** the bridge log showed red
falling asleep twice in one afternoon ("kiosk: woke up", then Wi-Fi
reconnecting). The second time was during an install that sent no input for
a few minutes. The system's own idle timer put it to sleep, and the address
changed when it woke. Nothing crashed.

- Use `vita_keep_awake on=true` before long unattended work, and set it back
  to false afterwards. The screen stays on, so mind the battery.
- A Vita that goes into real sleep drops Wi-Fi. On a test console, the owner
  can turn off Settings > System > Power Save Settings > "Enter Standby Mode
  Automatically" so it never sleeps on its own while plugged in.
- Sending too much at once over Wi-Fi has dropped the Vita's Wi-Fi for
  minutes. Run one big transfer at a time; `vita_install` already does that.

## Restarting a console

A restart is the one thing that reliably takes a console out of reach:

- After a restart a Vita stops at its lock screen. If nothing clears it, the
  panel switches off and the console sleeps within about a minute, with
  Wi-Fi off. It then needs one short button press from a person.
- On red this happened twice on 2026-11-11 (dark for 22 and 9 minutes), with
  and without a new plugin in the config. It was not a failed boot.
- Why nothing clears the lock screen on red: its developer bridge only
  swipes it away in "agent mode" (since bridge 8.5), and the bridge is not
  even loaded until Home has waited behind the lock screen.
- So `vita_reboot` asks for `someone_can_press_a_button=true`, waits up to
  3 minutes, and says what to ask the owner for if the console does not
  return. Never ask them to hold power for this.

## Recipes

**Open an app:** `vita_launch title_id=VITAOS001` (VitaOS). If a game is
already running, add `force=true` to close it first.

**Update VitaOS (or any installed app):**

1. Run `vita_install vpk=/path/VitaOS.vpk launch=true`. It:
   - checks the battery;
   - holds the console awake;
   - sets `ux0:data/arcadehub/deploy.lock` so the developer bridge's kiosk
     doesn't reopen the app mid-write;
   - closes the app and waits until it has really exited;
   - backs up `ux0:app/<ID>` to `~/.vita-agent/backups/<console>/`;
   - writes each file (beside the old one, SHA-256 checked, then renamed)
     and removes files the new version no longer has;
   - verifies every file's size and the eboot's SHA-256.

   If the console drops off the network midway (sleep, a Wi-Fi hiccup, a new
   address), it waits up to 6 minutes, finds the console again by MAC and
   resumes from the file that failed. It rolls back to the backup only if it
   still can't finish. The awake hold and the lock are released at the end.
2. Take a screenshot. If the new build misbehaves, run
   `vita_rollback title_id=VITAOS001`.
3. A brand-new title ID can't be installed this way: the system's package
   installer has to register it once (VitaShell, or Agent Recovery's
   installer).

**Read a log:** `vita_tail path=ux0:data/arcadehub/fps.log lines=50`.

**After a crash:**

1. Run `vita_crash_dumps fetch=true`. With a VitaOS checkout found (or
   `VITAOS_SRC` set), it says which thread crashed and the code offset.
2. Pass `elf=` (the `-g` build of the same version) to get file:line.

**Look at the system UI:** the shell ignores injected buttons except PS, so
use `vita_tap`/`vita_swipe` there. Inside apps, buttons work.

**Confirm dialogs:** apps confirm with ✕; the system shell confirms with ○.

## Bridge at boot (needs the owner's OK; not done automatically)

Today the bridge only starts when an app loads its kernel half (`vakern`).
Two ways to make it start by itself, safest first.

**A. VitaOS opens at power-on (no new kernel line).**

1. VitaOS loads `ux0:data/vita-agent/vakern.skprx` at start if the file is
   on the card, and its Settings > VitaOS > Start at power-on adds one
   user-mode line under `*main` (with a backup of `config.txt`).
2. Result: power on → VitaOS opens → bridge up, with no tai `*KERNEL`
   change.
3. Undo: Settings > VitaOS > VitaOS plugin > Remove the plugin.

**B. vakern from tai config.**

1. Add `ur0:tai/vakern.skprx` under `*KERNEL`. The bridge then starts with
   the system, even if no app opens.
2. Higher risk: a kernel plugin that fails at boot can stop the console from
   starting. Hold L at power-on to skip plugins.
3. Back up `config.txt` beside itself first. Undo: delete that line (or
   restore the backup) and restart.

Either way, it changes how the console starts, so describe the change and
how to undo it, and wait for the owner's OK before doing it.
