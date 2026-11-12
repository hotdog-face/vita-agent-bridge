#!/usr/bin/env python3
"""MCP server for PS Vitas running vita-agent-bridge: hands-free.

Look at the screen, press something, look again, on any console on the LAN,
by name. Speaks MCP (JSON-RPC 2.0, newline-delimited) over stdio. Standard
library only.

    claude mcp add --scope user vita -- python3 /path/to/vita-agent-bridge/mcp/vita_mcp.py

Consoles are found by scanning the subnet for the bridge's port and are told
apart by their Wi-Fi MAC address, so a new DHCP address changes nothing. Names
and rules live in consoles.json next to this file (see consoles.example.json):

    {"red":  {"mac": "aa:bb:cc:dd:ee:01", "default": true},
     "blue": {"mac": "aa:bb:cc:dd:ee:02", "protected": true}}

A "protected" console gets the looking tools only (status, screenshot, reading
files, battery): nothing that writes, launches, installs, presses or reboots.

The token: VITA_TOKEN, VITA_TOKEN_FILE / ~/.vita-agent-token, or the macOS
Keychain (VITA_TOKEN_KEYCHAIN, default "vita-bridge-companion-token").
VITA_HOST still works and pins one address (no scanning, no names).

GUIDE.md next to this file is what agents read for recipes (vita_guide).
"""
import base64
import concurrent.futures as cf
import contextlib
import hashlib
import datetime
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "cli"))
import vita as cli  # noqa: E402

SERVER_VERSION = "2.0.0"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SUBNET = os.environ.get("VITA_SUBNET", "192.168.1")
CONSOLES = Path(os.environ.get("VITA_CONSOLES", HERE / "consoles.json"))
STATE = Path(os.environ.get("VITA_STATE", Path.home() / ".vita-agent"))
BACKUPS = STATE / "backups"
CHANGES = STATE / "changes.jsonl"
CACHE = STATE / "addresses.json"
PORTS = {1348: "bridge", 1344: "agent recovery", 1337: "VitaShell FTP"}
SYSTEM_FILES = ("sce_sys/package/", "sce_pfs/", "sce_sys/clearsign", "sce_sys/keystone")


# ---------- consoles: names, MACs, addresses ----------

def _norm_mac(mac):
    parts = re.split("[:-]", mac.strip().lower())
    return ":".join(p.zfill(2) for p in parts) if len(parts) == 6 else ""


def consoles():
    try:
        data = json.loads(CONSOLES.read_text())
    except (OSError, ValueError):
        return {}
    return {name: dict(c, mac=_norm_mac(c.get("mac", ""))) for name, c in data.items()}


def default_console():
    cs = consoles()
    for name, c in cs.items():
        if c.get("default"):
            return name
    unprotected = [n for n, c in cs.items() if not c.get("protected")]
    return unprotected[0] if len(unprotected) == 1 else None


def arp_table():
    """IP -> MAC from this computer's ARP cache."""
    try:
        out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {m.group(1): _norm_mac(m.group(2))
            for m in re.finditer(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]+)", out)}


def _open(ip, port, timeout=0.6):
    try:
        socket.create_connection((ip, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def scan(ports=(1348, 1344)):
    """Every address on the subnet with one of these ports open: {ip: [ports]}.
    The connection attempts also fill the ARP cache, which names them."""
    found = {}
    jobs = [("%s.%d" % (SUBNET, i), p) for i in range(1, 255) for p in ports]
    with cf.ThreadPoolExecutor(max_workers=128) as pool:
        for (ip, p), ok in zip(jobs, pool.map(lambda j: _open(*j), jobs)):
            if ok:
                found.setdefault(ip, []).append(p)
    return found


def _load_cache():
    try:
        return json.loads(CACHE.read_text())
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    STATE.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(cache, indent=1))


def locate(name, rescan=False):
    """(ip, how) for a console by name, or (None, why not)."""
    cs = consoles()
    if name not in cs:
        return None, "unknown console %r (consoles.json has: %s)" % (name, ", ".join(cs) or "none")
    mac = cs[name]["mac"]
    cache = _load_cache()
    ip = cache.get(name)
    if ip and not rescan and _open(ip, 1348, 1.5) and arp_table().get(ip) == mac:
        return ip, "last known address"
    found = scan()
    arp = arp_table()
    for addr in found:
        if arp.get(addr) == mac and 1348 in found[addr]:
            cache[name] = addr
            _save_cache(cache)
            return addr, "found by scan"
    for addr, m in arp.items():            # on the network, but no bridge?
        if m == mac and addr.startswith(SUBNET + "."):
            ports = [p for p in PORTS if _open(addr, p, 1.0)]
            if not ports:                  # only a stale ARP entry: it is not really there
                break
            if 1348 in ports:              # the quick scan missed a slow first answer: it is up
                cache[name] = addr
                _save_cache(cache)
                return addr, "found by address"
            return None, ("%s is at %s but the bridge is not running (open: %s). Something on the console has to "
                          "start it: VitaOS's developer build or Agent Recovery, or the boot setup in vita_guide."
                          % (name, addr, ", ".join(PORTS[p] for p in ports) or "nothing"))
    return None, ("%s is not on the network: asleep, Wi-Fi off, or switched off. A Vita cannot be woken over "
                  "Wi-Fi: someone has to press its power button." % name)


def resolve(name):
    if os.environ.get("VITA_HOST"):
        return os.environ["VITA_HOST"], "VITA_HOST"
    return locate(name)


# ---------- the change log: what an agent did, and how to undo it ----------

def note_change(console, action, detail, undo=""):
    STATE.mkdir(parents=True, exist_ok=True)
    with CHANGES.open("a") as f:
        f.write(json.dumps({"time": datetime.datetime.now().isoformat(timespec="seconds"), "console": console,
                            "action": action, "detail": detail, "undo": undo}) + "\n")


# ---------- tool table ----------

READ_ONLY = {"vita_screenshot", "vita_list_files", "vita_read_file", "vita_tail", "vita_file_info",
             "vita_free_space", "vita_battery", "vita_download_file", "vita_sha256", "vita_crash_dumps", "vita_apps"}
CONSOLE = {"console": {"type": "string", "description": "Console name from consoles.json (default: the one marked default)."}}


def schema(props=None, required=()):
    p = dict(CONSOLE)
    p.update(props or {})
    return {"type": "object", "properties": p, "required": list(required)}


def plain(props=None):
    return {"type": "object", "properties": props or {}}


S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
TOOLS = [
    ("vita_guide", "Recipes, rules and known quirks. Read this first.", plain()),
    ("vita_status", "Every known console: where it is, what answers, what is on screen, battery. Start here.",
     plain({"rescan": B})),
    ("vita_find", "Scan the LAN for anything with the bridge, Agent Recovery or VitaShell FTP open, named by MAC.", plain()),
    ("vita_changes", "What agents changed on the consoles, newest last, with how to undo each.", plain({"last": I})),
    ("vita_screenshot", "PNG of the screen (app and shell composited). half=true: 480x272, 4x faster.", schema({"half": B})),
    ("vita_press", "Press buttons in order: cross circle square triangle up down left right l r start select ps.",
     schema({"buttons": {"type": "array", "items": S}, "hold_ms": I}, ["buttons"])),
    ("vita_tap", "Touch the front screen at x,y (960x544). The system UI takes touch, not buttons.",
     schema({"x": I, "y": I, "hold_ms": I}, ["x", "y"])),
    ("vita_swipe", "Drag from x1,y1 to x2,y2 over ms.", schema({"x1": I, "y1": I, "x2": I, "y2": I, "ms": I},
                                                               ["x1", "y1", "x2", "y2"])),
    ("vita_unlock", "Swipe the lock screen away.", schema()),
    ("vita_launch", "Start an app by title ID (VITAOS001 is VitaOS); waits until it runs. force closes what is open.",
     schema({"title_id": S, "force": B}, ["title_id"])),
    ("vita_close_app", "End an app by title ID, or the one in front.", schema({"title_id": S})),
    ("vita_apps", "Installed apps (title IDs in ux0:app) and what is running.", schema()),
    ("vita_list_files", "List a folder (ux0:data, ur0:tai, ...).", schema({"path": S}, ["path"])),
    ("vita_read_file", "A file's contents (text inline up to max_inline_bytes, else saved on this computer).",
     schema({"path": S, "max_inline_bytes": I}, ["path"])),
    ("vita_tail", "The last lines of a log file on the console.", schema({"path": S, "lines": I}, ["path"])),
    ("vita_crash_dumps", "Crash dumps in ux0:data, newest first. fetch=true downloads the newest and, with VitaOS's "
     "tools/crashdump.py, says which thread crashed and where (elf= the matching build for line numbers).",
     schema({"fetch": B, "elf": S})),
    ("vita_file_info", "Size and date of a path.", schema({"path": S}, ["path"])),
    ("vita_download_file", "Copy a file or folder from the console to this computer.",
     schema({"remote_path": S, "local_path": S}, ["remote_path", "local_path"])),
    ("vita_upload_file", "Copy a file or folder to the console, SHA-256 checked. Refused under tai/.",
     schema({"local_path": S, "remote_path": S}, ["local_path", "remote_path"])),
    ("vita_make_folder", "Create a folder (parents too).", schema({"path": S}, ["path"])),
    ("vita_copy", "Copy on the console.", schema({"src": S, "dst": S}, ["src", "dst"])),
    ("vita_move", "Move or rename on the console.", schema({"src": S, "dst": S}, ["src", "dst"])),
    ("vita_delete", "Delete a file or folder (device roots and top-level folders are refused). Final.",
     schema({"path": S}, ["path"])),
    ("vita_sha256", "SHA-256 of a file, computed on the console.", schema({"path": S}, ["path"])),
    ("vita_fetch_url", "The console downloads a URL itself (its TLS is old: GitHub's CDN often refuses it).",
     schema({"url": S, "remote_path": S, "sha256": S}, ["url", "remote_path"])),
    ("vita_free_space", "Free space on a device (ux0:, ur0:, ...).", schema({"device": S})),
    ("vita_battery", "Battery percent, charging, temperature.", schema()),
    ("vita_keep_awake", "Hold the screen on (true) during long work, or give it back (false).", schema({"on": B}, ["on"])),
    ("vita_reboot", "Cold reset, then waits up to 3 minutes for the console. A Vita stops at its lock screen after "
     "a restart and usually sleeps within a minute unless someone unlocks it, so this needs a person nearby: pass "
     "someone_can_press_a_button=true.", schema({"someone_can_press_a_button": B})),
    ("vita_install", "Update an installed app from a VPK over the bridge: closes it, backs up ux0:app/<ID> to this "
     "computer, writes the new files (each SHA-256 checked) and rolls back by itself if anything fails. A first "
     "install of a new title ID still needs VitaShell or Agent Recovery.", schema({"vpk": S, "launch": B}, ["vpk"])),
    ("vita_rollback", "Put an app back the way the last vita_install found it (or a named backup from vita_changes).",
     schema({"title_id": S, "backup": S}, ["title_id"])),
]
TOOL_LIST = [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]


def text(body):
    return {"content": [{"type": "text", "text": body}]}


# ---------- tools that span consoles ----------

def tool_status(args):
    cs = consoles()
    if not cs:
        if os.environ.get("VITA_HOST"):
            ip = os.environ["VITA_HOST"]
            return text("%s: %s\n%s" % (ip, cli.line(ip, "status", 10), cli.line(ip, "battery", 15)))
        return text("No consoles.json next to the server (copy consoles.example.json), so consoles have no names. "
                    "vita_find lists what is on the network.")
    rows = []
    for name, info in cs.items():
        ip, how = locate(name, bool(args.get("rescan")))
        tag = " (protected: looking only)" if info.get("protected") else ""
        if not ip:
            rows.append("%s%s: %s" % (name, tag, how))
            continue
        try:
            rows.append("%s%s at %s (%s)\n  %s\n  %s\n  agent recovery: %s" % (
                name, tag, ip, how, cli.line(ip, "status", 10), cli.line(ip, "battery", 15),
                "running" if _open(ip, 1344, 1.0) else "not running"))
        except (OSError, SystemExit) as e:
            rows.append("%s%s at %s: the bridge did not answer (%s)" % (name, tag, ip, e))
    return text("\n".join(rows))


def tool_find(args):
    found = scan((1348, 1344, 1337))
    arp = arp_table()
    by_mac = {c["mac"]: n for n, c in consoles().items()}
    if not found:
        return text("Nothing on %s.x has the bridge, Agent Recovery or VitaShell FTP open." % SUBNET)
    return text("\n".join("%-15s %s  %-8s open: %s" % (ip, arp.get(ip, "?"), by_mac.get(arp.get(ip), "unknown"),
                                                       ", ".join(PORTS[p] for p in sorted(ps)))
                          for ip, ps in sorted(found.items(), key=lambda kv: int(kv[0].split(".")[-1]))))


def tool_changes(args):
    try:
        lines = CHANGES.read_text().splitlines()
    except OSError:
        return text("No changes logged yet.")
    return text("\n".join(lines[-int(args.get("last", 20)):]))


def tool_guide(args):
    try:
        return text((HERE / "GUIDE.md").read_text())
    except OSError:
        return text("GUIDE.md is missing next to the server.")


# ---------- reading ----------

def read_bytes(ip, path, timeout=120):
    with cli.connect(ip, "get " + path, timeout=timeout) as c:
        f = c.makefile("rb")
        head = f.readline(128).decode(errors="replace").strip()
        if not head.startswith("OK get "):
            raise OSError(head or "no reply")
        return f.read(int(head.split()[2]))


def tool_crash_dumps(ip, args):
    def when(n):
        part = n.split("-")[1] if n.count("-") else ""
        return int(part) if part.isdigit() else 0
    dumps = sorted((n for d, _, n in cli.listing(ip, "ux0:data") if n.startswith("psp2core-") and ".psp2dmp" in n),
                   key=when, reverse=True)
    if not dumps:
        return text("No crash dumps in ux0:data.")
    out = ["%d dump(s), newest first:" % len(dumps)] + dumps[:10]
    if args.get("fetch"):
        local = STATE / "dumps" / dumps[0]
        local.parent.mkdir(parents=True, exist_ok=True)
        cli.get(ip, "ux0:data/" + dumps[0], str(local))
        out.append("saved to %s" % local)
        candidates = [Path(os.environ.get("VITAOS_SRC", "/nonexistent")) / "tools/crashdump.py",
                      HERE.parent.parent / "VitaOS/tools/crashdump.py"]
        reader = next((p for p in candidates if p.is_file()), None)
        if reader:
            cmd = [sys.executable, str(reader), str(local)] + ([args["elf"]] if args.get("elf") else [])
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            out.append((r.stdout or r.stderr)[-4000:])
        else:
            out.append("(set VITAOS_SRC to a VitaOS checkout to read it: tools/crashdump.py)")
    return text("\n".join(out))


def foreground_pid(status):
    """The foreground app's pid from a status line, 0 if none is in front.
    (The bridge prints the app's pid first, then the shell's.)"""
    m = re.search(r"pid=0x([0-9A-Fa-f]+)", status)
    return int(m.group(1), 16) if m else 0


def launch(ip, tid, force=False):
    """Launch and make sure it is really in front. Right after another app
    closes, the first launch often only opens the app's LiveArea page; so
    check, and launch again (up to three times)."""
    replies = []
    for attempt in range(3):
        reply = cli.line(ip, "launch %s%s" % (tid, " force" if force and attempt == 0 else ""), 45)
        if reply.startswith("ERR launch") and force:          # older bridges (8.x) have no "force"
            reply = cli.line(ip, "launch " + tid, 45)
        replies.append(reply)
        for _ in range(30):                                    # a cold start can take ~10 s
            time.sleep(0.5)
            if foreground_pid(cli.line(ip, "status", 10)):
                return "%s is in front (%d launch%s)\n%s" % (tid, attempt + 1, "es" if attempt else "",
                                                             "\n".join(replies))
    return ("%s did not come to the front after 3 launches. It may be waiting on its LiveArea page "
            "(take a screenshot; Start/Continue is usually at vita_tap 480 316):\n%s\n%s"
            % (tid, "\n".join(replies), cli.line(ip, "status", 10)))


def tool_apps(ip, args):
    ids = [n for d, _, n in cli.listing(ip, "ux0:app") if d and len(n) == 9]
    return text("status: %s\n%d apps: %s" % (cli.line(ip, "status", 10), len(ids), " ".join(ids)))


# ---------- install with backup and rollback ----------

def vpk_title_id(z):
    sfo = z.read("sce_sys/param.sfo")
    key_off, data_off, count = struct.unpack_from("<III", sfo, 8)
    for i in range(count):
        ko, _, length, _, do = struct.unpack_from("<HHIII", sfo, 20 + i * 16)
        end = sfo.index(b"\0", key_off + ko)
        if sfo[key_off + ko:end] == b"TITLE_ID":
            return sfo[data_off + do:data_off + do + length].rstrip(b"\0").decode()
    raise ValueError("no TITLE_ID in param.sfo")


class Link:
    """The console's current address, re-found by MAC if it drops off the
    network mid-operation (sleep, Wi-Fi hiccup, new DHCP address)."""

    def __init__(self, name, ip):
        self.name, self.ip = name, ip

    def wait_back(self, seconds=360):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if _open(self.ip, 1348, 2.0):
                return True
            if self.name in consoles():
                ip, _ = locate(self.name, rescan=True)
                if ip:
                    self.ip = ip
                    return True
            time.sleep(10)
        return False


DROP_WORDS = ("connection dropped", "connection closed", "no reply", "timed out", "short read", "host is down",
              "no route", "network is unreachable", "connection refused", "connection reset")


def is_drop(e):
    """A lost connection, as opposed to an answer from the bridge ("ERR ...")."""
    if isinstance(e, (socket.timeout, ConnectionError, TimeoutError)):
        return True
    msg = str(e).lower()
    return isinstance(e, OSError) and not msg.startswith("err ") and any(w in msg for w in DROP_WORDS)


def guarded(link, fn, *args, tries=3):
    """Run fn(ip, ...), waiting out a dropped connection and trying again."""
    for attempt in range(tries):
        try:
            return fn(link.ip, *args)
        except (OSError, socket.timeout) as e:
            if not is_drop(e) or attempt == tries - 1:
                raise
            if not link.wait_back():
                raise OSError("%s did not come back within 6 minutes: %s" % (link.name, e))
            cli.line(link.ip, "awake 1", 15)              # a sleep took the hold with it


def hold(ip, on):
    """Keep the console awake and stop the developer bridge's kiosk from
    reopening apps (its deploy.lock) for the length of an install."""
    lock = "ux0:data/arcadehub/deploy.lock"
    try:
        cli.line(ip, "awake %d" % (1 if on else 0), 15)
    except (OSError, SystemExit):
        pass
    try:
        if on and cli.line(ip, "stat ux0:data/arcadehub", 15).startswith("OK stat d"):
            empty = Path(tempfile.gettempdir()) / "vita-deploy.lock"
            empty.write_bytes(b"vita_mcp install\n")
            cli._put(ip, str(empty), lock)
        elif not on and cli.line(ip, "stat " + lock, 15).startswith("OK stat f"):
            cli.job_run(ip, "rm " + lock)
    except (OSError, SystemExit):
        pass


def battery_ok(ip):
    m = re.search(r"battery (\d+)% charging=(\d) plugged=(\d)", cli.line(ip, "battery", 15))
    return not m or int(m.group(1)) >= 15 or m.group(3) == "1"


def ensure_closed(ip, tid, seconds=15):
    """Close the app and wait until nothing is in front for two checks in a
    row: `close` returns before the app has let go of its files, and the
    developer bridge can reopen Home a moment later (EACCES on every write)."""
    cli.line(ip, "close " + tid, 30)
    quiet = 0
    for _ in range(seconds * 2):
        time.sleep(0.5)
        quiet = quiet + 1 if not foreground_pid(cli.line(ip, "status", 10)) else 0
        if quiet >= 2:
            return True
        if quiet == 0:
            cli.line(ip, "close " + tid, 30)
    return False


def put_app_file(ip, tid, local, remote, tries=5):
    """Upload one file of an app, closing the app again if it holds the file."""
    for attempt in range(tries):
        try:
            return cli._retry_busy(cli._put, ip, local, remote)
        except OSError as e:
            if "0x8001000D" not in str(e) or attempt == tries - 1:
                raise
            ensure_closed(ip, tid)


def remove_quietly(ip, path):
    """rm, where "not there" (0x80010002) counts as done."""
    try:
        cli.job_run(ip, "rm " + path)
    except OSError as e:
        if "80010002" not in str(e):
            raise


def remote_tree(ip, root):
    """{relative path: size} for every file under root."""
    out = {}

    def walk(path, rel):
        for d, size, name in cli.listing(ip, path):
            if d:
                walk(path + "/" + name, rel + name + "/")
            else:
                out[rel + name] = size
    walk(root, "")
    return out


def clean_parts(ip, root, tree):
    """Half-written uploads (".part") from an interrupted run: never app files."""
    for rel in [r for r in tree if r.endswith(".part")]:
        remove_quietly(ip, "%s/%s" % (root, rel))
        tree.pop(rel)


def restore(link, tid, backup):
    root = "ux0:app/" + tid
    files = [f for f in json.loads((backup.parent / (backup.name + ".files.json")).read_text())
             if not f.endswith(".part")]
    guarded(link, ensure_closed, tid)
    now = guarded(link, remote_tree, root)
    guarded(link, clean_parts, root, now)
    for rel in files:
        guarded(link, put_app_file, tid, str(backup / rel), root + "/" + rel)
    for rel in sorted(set(now) - set(files)):
        if not rel.startswith(SYSTEM_FILES):
            guarded(link, remove_quietly, "%s/%s" % (root, rel))


def verify(link, root, expected, stage_file=None, rel=None):
    """Every expected file there with the right size; one file hashed too."""
    tree = guarded(link, remote_tree, root)
    bad = [r for r, size in expected.items() if tree.get(r) != size]
    if bad:
        raise OSError("verify: %d file(s) wrong or missing, e.g. %s" % (len(bad), bad[0]))
    if stage_file and rel:
        want = hashlib.sha256(Path(stage_file).read_bytes()).hexdigest()
        got = guarded(link, cli.job_run, "sha256 %s/%s" % (root, rel)).split()[-1]
        if got != want:
            raise OSError("verify: %s does not match (sha256)" % rel)


def tool_install(name, ip, args):
    vpk = Path(args["vpk"]).expanduser()
    with zipfile.ZipFile(vpk) as z:
        tid = vpk_title_id(z)
        if not re.fullmatch(r"[A-Z0-9]{9}", tid):
            return text("Bad title ID %r in the VPK." % tid)
        if re.fullmatch(r"MVZA0000[1-5]", tid):
            return text("Refusing: %s is one of the agent's own apps." % tid)
        root = "ux0:app/" + tid
        if not cli.line(ip, "stat %s/eboot.bin" % root, 30).startswith("OK stat f"):
            return text("%s is not installed on %s. A first install needs the system's package installer: use "
                        "VitaShell (or Agent Recovery's installer); after that vita_install keeps it current."
                        % (tid, name))
        if not battery_ok(ip):
            return text("Not now: %s's battery is under 15%% and it is not plugged in." % name)
        stage = Path(tempfile.mkdtemp(prefix="vita-install-"))
        z.extractall(stage)
    link = Link(name, ip)
    backup = BACKUPS / name / ("%s-%s" % (tid, time.strftime("%Y%m%d-%H%M%S")))
    log = []
    wrote = False
    hold(link.ip, True)                                         # awake, and no kiosk relaunches meanwhile
    try:
        guarded(link, ensure_closed, tid)                       # never write under a running app
        before = guarded(link, remote_tree, root)
        guarded(link, clean_parts, root, before)
        backup.mkdir(parents=True, exist_ok=True)
        guarded(link, cli.get, root, str(backup))
        got = {str(p.relative_to(backup)).replace(os.sep, "/") for p in backup.rglob("*") if p.is_file()}
        if got != set(before):
            raise OSError("backup incomplete (%d of %d files): nothing was changed" % (len(got), len(before)))
        (backup.parent / (backup.name + ".files.json")).write_text(json.dumps(sorted(before)))
        log.append("backed up %d files to %s" % (len(before), backup))
        new = sorted(str(p.relative_to(stage)).replace(os.sep, "/") for p in stage.rglob("*") if p.is_file())
        new = [p for p in new if not p.startswith("sce_sys/package/")]   # installer data, not app files
        wrote = True
        guarded(link, ensure_closed, tid)                       # the backup took a while: close it again
        for rel in new:                                         # each file: written beside, SHA-256 checked, renamed
            guarded(link, put_app_file, tid, str(stage / rel), root + "/" + rel)
        log.append("wrote %d files (each SHA-256 checked on the console)" % len(new))
        for rel in sorted(set(before) - set(new)):
            if not rel.startswith(SYSTEM_FILES):
                guarded(link, remove_quietly, "%s/%s" % (root, rel))
        verify(link, root, {r: (stage / r).stat().st_size for r in new},
               stage / "eboot.bin" if "eboot.bin" in new else None, "eboot.bin")
        log.append("verified: every file the right size, eboot.bin's SHA-256 matches")
        note_change(name, "install", "%s from %s (backup %s)" % (tid, vpk.name, backup),
                    "vita_rollback title_id=%s console=%s" % (tid, name))
    except Exception as e:
        log.append("FAILED: %s" % e)
        if wrote:
            try:
                restore(link, tid, backup)
                log.append("rolled back to the backup")
                note_change(name, "install failed, rolled back", tid)
            except Exception as e2:
                log.append("ROLLBACK FAILED: %s. The backup is at %s (vita_rollback once the console answers)."
                           % (e2, backup))
        return {"content": [{"type": "text", "text": "\n".join(log)}], "isError": True}
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        hold(link.ip, False)
    if link.ip != ip:
        log.append("(the console came back at %s)" % link.ip)
    if args.get("launch"):
        log.append(launch(link.ip, tid, True))
    return text("\n".join(log))


def tool_rollback(name, ip, args):
    tid = args["title_id"]
    cands = [c for c in sorted((BACKUPS / name).glob(tid + "-*")) if c.is_dir()]
    if args.get("backup"):
        cands = [c for c in cands if c.name == Path(args["backup"]).name]
    if not cands:
        return text("No backup of %s from %s on this computer." % (tid, name))
    link = Link(name, ip)
    hold(ip, True)
    try:
        restore(link, tid, cands[-1])
    finally:
        hold(link.ip, False)
    note_change(name, "rollback", "%s to %s" % (tid, cands[-1].name))
    return text("%s restored from %s" % (tid, cands[-1]))


def tool_reboot(name, ip, args):
    """Cold reset, then wait and say plainly whether the console came back.
    After a restart a Vita stops at its lock screen, and if nobody (and
    nothing) clears that, the panel goes off and it sleeps within about a
    minute, taking Wi-Fi with it. Seen twice on red, 2026-11-11: dark for 22
    minutes until a button press, with and without any new plugin."""
    if not args.get("someone_can_press_a_button"):
        return text("Not restarted. After a restart the console stops at its lock screen and usually goes dark "
                    "and off the network within a minute; it then needs a person to press a button. Call again "
                    "with someone_can_press_a_button=true once the owner knows that.")
    note_change(name, "reboot", "cold reset")
    reply = cli.line(ip, "reboot")
    link = Link(name, ip)
    t0 = time.time()
    time.sleep(10)
    while time.time() - t0 < 180:
        if _open(link.ip, 1348, 2.0):
            try:
                return text("%s\nback after %d s at %s\n%s" % (reply, time.time() - t0, link.ip, cli.line(link.ip, "status", 10)))
            except (OSError, SystemExit):
                pass
        time.sleep(5)
    where = locate(name, rescan=True)[1] if name in consoles() else "no answer at %s" % ip
    return text("%s\nNot back after 3 minutes: %s\nThis is the usual lock-screen sleep, not a failed boot: ask the owner "
                "for one short press of the PS or power button. Do not hold power." % (reply, where))


# ---------- dispatch ----------

def call(tool, args):
    """stdout is the MCP transport: anything the CLI prints goes to stderr."""
    with contextlib.redirect_stdout(sys.stderr):
        return _call(tool, args)


def _call(tool, args):
    if tool == "vita_guide":
        return tool_guide(args)
    if tool == "vita_status":
        return tool_status(args)
    if tool == "vita_find":
        return tool_find(args)
    if tool == "vita_changes":
        return tool_changes(args)
    if os.environ.get("VITA_HOST"):
        name = args.get("console") or "VITA_HOST"
    else:
        name = args.get("console") or default_console()
        if not name:
            return text("Say which console (console=...): consoles.json marks none as default.")
        if consoles().get(name, {}).get("protected") and tool not in READ_ONLY:
            return text("%s is protected: only looking is allowed there (status, screenshots, reading files)." % name)
    ip, how = resolve(name)
    if not ip:
        return text(how)
    a = args
    if tool == "vita_screenshot":
        out = Path(tempfile.gettempdir()) / ("vita-%s.png" % re.sub(r"\W", "", name))
        cli.shot(ip, str(out), bool(a.get("half")))
        return {"content": [{"type": "image", "data": base64.b64encode(out.read_bytes()).decode(),
                             "mimeType": "image/png"}]}
    if tool == "vita_press":
        return text("\n".join(cli.line(ip, "hold %d %d" % (cli.mask(b), int(a.get("hold_ms", 100)))) for b in a["buttons"]))
    if tool == "vita_tap":
        return text(cli.line(ip, "touch %d %d %d" % (a["x"], a["y"], int(a.get("hold_ms", 120)))))
    if tool == "vita_swipe":
        return text(cli.line(ip, "swipe %d %d %d %d %d" % (a["x1"], a["y1"], a["x2"], a["y2"], int(a.get("ms", 400)))))
    if tool == "vita_unlock":
        return text(cli.line(ip, "unlock", 30))
    if tool == "vita_launch":
        return text(launch(ip, a["title_id"], bool(a.get("force"))))
    if tool == "vita_close_app":
        return text(cli.line(ip, "close " + a["title_id"]) if a.get("title_id") else cli.line(ip, "kill-fg"))
    if tool == "vita_apps":
        return tool_apps(ip, a)
    if tool == "vita_list_files":
        return text("\n".join("%s %10s %s" % ("d" if d else "-", "" if d else size, n)
                              for d, size, n in cli.listing(ip, a["path"])))
    if tool == "vita_read_file":
        data = read_bytes(ip, a["path"])
        if len(data) <= int(a.get("max_inline_bytes", 64 * 1024)):
            try:
                return text(data.decode())
            except UnicodeDecodeError:
                pass
        out = Path(tempfile.gettempdir()) / Path(a["path"].replace(":", "_")).name
        out.write_bytes(data)
        return text("%d bytes saved to %s" % (len(data), out))
    if tool == "vita_tail":
        return text("\n".join(read_bytes(ip, a["path"]).decode(errors="replace").splitlines()[-int(a.get("lines", 40)):]))
    if tool == "vita_crash_dumps":
        return tool_crash_dumps(ip, a)
    if tool == "vita_file_info":
        return text(cli.line(ip, "stat " + a["path"], 60))
    if tool == "vita_download_file":
        n = cli.get(ip, a["remote_path"], os.path.expanduser(a["local_path"]))
        return text("%d bytes to %s" % (n, a["local_path"]))
    if tool == "vita_upload_file":
        r = cli.put(ip, os.path.expanduser(a["local_path"]), a["remote_path"])
        note_change(name, "upload", "%s -> %s" % (a["local_path"], a["remote_path"]))
        return text(r)
    if tool == "vita_make_folder":
        return text(cli.line(ip, "mkdir " + a["path"], 60))
    if tool in ("vita_copy", "vita_move"):
        r = cli.job_run(ip, "%s %s\t%s" % ("cp" if tool == "vita_copy" else "mv", a["src"], a["dst"]))
        note_change(name, tool[5:], "%s -> %s" % (a["src"], a["dst"]))
        return text(r)
    if tool == "vita_delete":
        r = cli.job_run(ip, "rm " + a["path"])
        note_change(name, "delete", a["path"], "none: deletes are final")
        return text(r)
    if tool == "vita_sha256":
        return text(cli.job_run(ip, "sha256 " + a["path"]).split()[-1])
    if tool == "vita_fetch_url":
        sha = a.get("sha256", "")
        return text(cli.job_run(ip, "fetch %s\t%s%s" % (a["url"], a["remote_path"], "\t" + sha if sha else "")))
    if tool == "vita_free_space":
        return text(cli.line(ip, "df " + a.get("device", "ux0:")))
    if tool == "vita_battery":
        return text(cli.line(ip, "battery", 30))
    if tool == "vita_keep_awake":
        return text(cli.line(ip, "awake " + ("1" if a["on"] else "0")))
    if tool == "vita_reboot":
        return tool_reboot(name, ip, a)
    if tool == "vita_install":
        return tool_install(name, ip, a)
    if tool == "vita_rollback":
        return tool_rollback(name, ip, a)
    return text("unknown tool " + tool)


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            asked = (msg.get("params") or {}).get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[-1],
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "vita", "version": SERVER_VERSION}}
        elif method == "tools/list":
            result = {"tools": TOOL_LIST}
        elif method == "tools/call":
            params = msg.get("params", {})
            try:
                result = call(params.get("name", ""), params.get("arguments") or {})
            except (Exception, SystemExit) as e:          # the CLI exits on errors: never kill the server
                result = {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
        elif mid is None:
            continue
        else:
            result = {}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
