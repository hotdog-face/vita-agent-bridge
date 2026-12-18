"""Portable input plans for the stdio MCP server. All timing is in milliseconds."""
import base64
from collections import OrderedDict, namedtuple
import hashlib
import json
import re
import time

import vita as cli


def integer(lo, hi, description):
    return {"type": "integer", "minimum": lo, "maximum": hi, "description": description}


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


AXES = ("lx", "ly", "rx", "ry")
AXIS = integer(0, 255, "0 left/up, 128 neutral, 255 right/down. Omitted axes are neutral.")
HOLD = integer(16, 10000, "Hold duration in ms.")
BUTTON = {"type": "string", "description": "One button or a chord such as L+cross."}
X = integer(0, 959, "Screen x at full resolution.")
Y = integer(0, 543, "Screen y at full resolution.")
PAD = {**dict.fromkeys(AXES, AXIS), "button": BUTTON, "hold_ms": HOLD}
TAP = {"x": X, "y": Y, "hold_ms": HOLD}
SWIPE = {"x1": X, "y1": Y, "x2": X, "y2": Y, "ms": HOLD}
WAIT = {"timeout_ms": integer(100, 15000, "Change deadline, default 5000 ms."),
        "min_change_percent": {"type": "number", "minimum": 0.1, "maximum": 100,
                               "description": "Percent of changed pixels, default 1. Try 0.25 for small highlights."}}
OPTIONS = {
    "return_screenshot": {"type": "boolean", "description": "Include the final half-size PNG."},
    "settle_ms": integer(0, 3000, "Delay before the final screenshot in ms, default 150."),
    "request_id": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,80}$",
                   "description": "Optional unique ID. Reuse for the same call only. Last 128 IDs per server process."},
}
STEP = obj({**PAD, **TAP, **SWIPE, **WAIT,
            "wait_ms": integer(1, 10000, "Pause between actions."),
            "wait_for_screen_change": {"type": "boolean", "description": "Wait for a visible change after the preceding input."}})
STEP["description"] = ("Choose one action per object: button and/or axes with optional hold_ms, "
                       "x/y tap, x1/y1/x2/y2 swipe, wait_ms, or wait_for_screen_change=true "
                       "with optional timeout_ms and min_change_percent.")
SCHEMAS = {
    "vita_press": obj({"buttons": {"type": "array", "items": BUTTON, "minItems": 1, "maxItems": 32},
                       "hold_ms": HOLD, **OPTIONS}, ["buttons"]),
    "vita_tap": obj({**TAP, **OPTIONS}, ["x", "y"]),
    "vita_swipe": obj({**SWIPE, **OPTIONS}, ["x1", "y1", "x2", "y2"]),
    "vita_stick": obj({**PAD, **OPTIONS}),
    "vita_sequence": obj({"actions": {"type": "array", "items": STEP, "minItems": 1, "maxItems": 32},
                          **OPTIONS}, ["actions"]),
    "vita_wait_for_change": obj({**WAIT, "return_screenshot": OPTIONS["return_screenshot"]}),
}
TOOLS = [
    {"name": name, "description": desc, "inputSchema": SCHEMAS[name]}
    for name, desc in [
        ("vita_stick", "Move either or both sticks for 100 ms by default. Supply at least one axis. "
         "Optional simultaneous button chord requires the pad-capable user module."),
        ("vita_sequence", "Run up to 32 ordered inputs and waits, up to 30 s of requested time. "
         "Validates all steps first. Stops on errors. Returns a screenshot by default. "
         "Example actions: [{\"button\":\"down\"},{\"wait_for_screen_change\":true}]."),
        ("vita_wait_for_change", "Watch for a visible change from the current screen. Returns a half-size PNG "
         "by default. A change does not guarantee that loading is complete."),
    ]
]
TOOLS.append({"name": "vita_capabilities",
              "description": "Check the live bridge and whether it advertises combined buttons and sticks. "
                             "Reports protocol support, not hardware model or game compatibility.",
              "inputSchema": obj({}), "annotations": {"readOnlyHint": True}})
Step = namedtuple("Step", "kind duration command threshold", defaults=["", 0])
# Receipts contain text only. Never cache screenshots or resend a partial sequence.
_receipts = OrderedDict()


def number(values, key, spec, default=None):
    value = values.get(key, default)
    types = (int, float) if spec["type"] == "number" else (int,)
    if type(value) not in types or not spec["minimum"] <= value <= spec["maximum"]:
        raise ValueError("Invalid or missing %s (%s..%s)" % (key, spec["minimum"], spec["maximum"]))
    return value


def keys(values, allowed):
    if not isinstance(values, dict) or set(values).difference(allowed):
        raise ValueError("Unexpected fields or mixed action types")


def step(a):
    if not isinstance(a, dict) or not a:
        raise ValueError("Expected an action object")
    if "wait_ms" in a:
        keys(a, {"wait_ms"})
        return Step("delay", number(a, "wait_ms", STEP["properties"]["wait_ms"]))
    if a.get("wait_for_screen_change") is True:
        keys(a, set(WAIT) | {"wait_for_screen_change"})
        return Step("change", number(a, "timeout_ms", WAIT["timeout_ms"], 5000),
                    threshold=number(a, "min_change_percent", WAIT["min_change_percent"], 1))
    if "x1" in a:
        keys(a, SWIPE)
        coords = [number(a, k, SWIPE[k]) for k in ("x1", "y1", "x2", "y2")]
        ms = number(a, "ms", HOLD, 400)
        return Step("swipe", ms, "swipe %d %d %d %d %d" % (*coords, ms))
    if "x" in a:
        keys(a, TAP)
        ms = number(a, "hold_ms", HOLD, 120)
        return Step("touch", ms, "touch %d %d %d" % (number(a, "x", X), number(a, "y", Y), ms))
    keys(a, PAD)
    ms = number(a, "hold_ms", HOLD, 100)
    mask = None
    if "button" in a:
        if not isinstance(a["button"], str) or not 1 <= len(a["button"]) <= 128:
            raise ValueError("Invalid button chord")
        try:
            mask = cli.mask(a["button"])
        except SystemExit as exc:
            raise ValueError(str(exc)) from None
    if any(k in a for k in AXES):
        axes = [number(a, k, AXIS, 128) for k in AXES]
        params = "%d %d %d %d %d" % (*axes, ms)
        if mask is not None:
            return Step("pad", ms, "pad %d %s" % (mask, params))
        return Step("stick", ms, "stick " + params)
    if mask is None:
        raise ValueError("Expected a button or stick axis")
    return Step("hold", ms, "hold %d %d" % (mask, ms))


def plan(name, args):
    keys(args, SCHEMAS[name]["properties"])
    shot = args.get("return_screenshot", name in ("vita_sequence", "vita_wait_for_change"))
    if type(shot) is not bool:
        raise ValueError("return_screenshot must be boolean")
    settle = number(args, "settle_ms", OPTIONS["settle_ms"], 150)
    if "request_id" in args and (not isinstance(args["request_id"], str) or
                                 not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", args["request_id"])):
        raise ValueError("Invalid request_id")
    action = {k: v for k, v in args.items() if k not in OPTIONS}
    if name == "vita_press":
        buttons = args.get("buttons")
        if not isinstance(buttons, list) or not 1 <= len(buttons) <= 32:
            raise ValueError("Expected 1 to 32 button presses")
        actions = [{"button": b, "hold_ms": args.get("hold_ms", 100)} for b in buttons]
    elif name == "vita_sequence":
        actions = args.get("actions")
        if not isinstance(actions, list) or not 1 <= len(actions) <= 32:
            raise ValueError("Expected 1 to 32 actions")
    elif name == "vita_wait_for_change":
        actions = [dict(action, wait_for_screen_change=True)]
        settle = 0
    else:
        if name == "vita_stick" and not any(k in args for k in AXES):
            raise ValueError("Supply at least one stick axis")
        actions = [action]
    steps = []
    for i, a in enumerate(actions, 1):
        try:
            steps.append(step(a))
        except ValueError as exc:
            raise ValueError("Step %d: %s" % (i, exc)) from None
    if sum(s.duration for s in steps) + (settle if shot else 0) > 30000:
        raise ValueError("Requested durations exceed 30 seconds")
    return steps, shot, settle


def read_retry(read, deadline=None):
    """Reconnect for interrupted observations only. Never replay a command that moves the UI."""
    for pause in (0.15, 0.4, None):
        remaining = 15 if deadline is None else min(15, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("Observation deadline exceeded")
        try:
            return read(remaining)
        except OSError:
            if pause is None or (deadline is not None and time.monotonic() + pause >= deadline):
                raise
            time.sleep(pause)


def observe(host, command):
    def read(timeout):
        reply = cli.line(host, command, timeout)
        if not reply:
            raise ConnectionError("Empty reply")
        if reply.startswith("ERR"):
            raise ValueError(reply)
        if not reply.startswith("OK "):
            raise ValueError("Unexpected bridge response")
        return reply
    return read_retry(read)


def capabilities(host):
    try:
        reply = observe(host, "caps")
    except ValueError as exc:
        if str(exc) != "ERR unknown command":
            raise
        # The 1.1 user module predates caps. Confirm the peer before identifying it.
        if not observe(host, "status").startswith("OK vita-agent-bridge 1.1 "):
            raise ValueError("Unrecognised bridge version") from None
        return []
    parts = reply.split()
    if parts[:2] != ["OK", "caps"]:
        raise ValueError("Unexpected capability response")
    return parts[2:]


def frame(host, half=True, deadline=None):
    return read_retry(lambda timeout: cli.capture(host, half, timeout)[0], deadline)


def image(screen):
    png = cli.png_bytes(*screen)
    return {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode("ascii")}


def changed_percent(before, after):
    if before[:2] != after[:2]:
        return 100.0
    a, b = before[2], after[2]
    if a == b:
        return 0.0
    # Ignore alpha and small variations in the visible RGB channels.
    changed = sum(abs(a[i] - b[i]) >= 24 or abs(a[i+1] - b[i+1]) >= 24 or
                  abs(a[i+2] - b[i+2]) >= 24 for i in range(0, len(a), 4))
    return 400.0 * changed / len(a)


def watch(host, baseline, action):
    deadline = time.monotonic() + action.duration / 1000
    while time.monotonic() < deadline:
        try:
            current = frame(host, deadline=deadline)
        except TimeoutError:
            raise TimeoutError("Screen change could not be verified within %d ms" % action.duration) from None
        if baseline is None:
            baseline = current
            continue
        delta = changed_percent(baseline, current)
        if delta >= action.threshold:
            return current, delta
        time.sleep(max(0, min(0.15, deadline - time.monotonic())))
    raise TimeoutError("No matching screen change within %d ms" % action.duration)


def run(host, steps, shot, settle):
    messages = []
    baseline = last = None
    stage = "Checking support"
    possible_input = False
    try:
        if any(s.kind == "pad" for s in steps) and "pad" not in capabilities(host):
            raise ValueError("This bridge lacks pad support. Update vabridge.suprx for simultaneous buttons and sticks.")
        for i, action in enumerate(steps):
            stage = "Step %d" % (i + 1)
            last = None
            if action.kind == "delay":
                time.sleep(action.duration / 1000)
                messages.append("OK wait %d ms" % action.duration)
            elif action.kind == "change":
                last, delta = watch(host, baseline, action)
                messages.append("OK change %.2f%%" % delta)
                baseline = None
            else:
                # Take the reference BEFORE input, even if the UI changes before its ACK.
                upcoming = next((s for s in steps[i+1:] if s.kind != "delay"), None)
                if upcoming and upcoming.kind == "change":
                    stage += " (reference screenshot)"
                    baseline = frame(host)
                    stage = "Step %d" % (i + 1)
                # Without a release interval two fast consecutive presses can
                # merge into one held button on games with a slow polling loop.
                if i and steps[i-1].command and baseline is None:
                    time.sleep(0.06)
                possible_input = True
                reply = cli.line(host, action.command)
                if reply.startswith("ERR "):
                    possible_input = action.kind in ("pad", "swipe", "touch") and reply != "ERR auth"
                    raise ValueError(reply)
                if reply not in ("OK " + action.kind, "OK " + action.kind + " rc=0x00000000"):
                    raise ConnectionError("Missing or unexpected input acknowledgement")
                possible_input = False
                messages.append(reply)
        content = [{"type": "text", "text": "\n".join(messages)}]
        if shot:
            stage = "Final screenshot"
            if last is None or settle:
                time.sleep(settle / 1000)
                last = frame(host)
            content.append(image(last))
        return {"content": content}
    except (OSError, ValueError, SystemExit) as exc:
        note = " Input may have run. Inspect the screen before continuing." if possible_input else ""
        reason = str(exc).rstrip(".") or type(exc).__name__
        messages.append("%s failed: %s.%s" % (stage, reason, note))
        return {"isError": True, "content": [{"type": "text", "text": "\n".join(messages)}]}


def control(host, name, args):
    steps, shot, settle = plan(name, args)
    key = args.get("request_id")
    if not key:
        return run(host, steps, shot, settle)
    fingerprint = hashlib.sha256(json.dumps([host, name, args], sort_keys=True).encode()).digest()
    if key in _receipts:
        old, error, summary = _receipts[key]
        if old != fingerprint:
            raise ValueError("request_id already used with different arguments")
        return {"isError": error, "content": [{"type": "text", "text":
                "Duplicate request. No inputs sent. Previous result:\n" + summary}]}
    if len(_receipts) >= 128:
        _receipts.popitem(last=False)
    _receipts[key] = (fingerprint, True, "Unconfirmed. Check the screen before continuing.")
    result = run(host, steps, shot, settle)
    _receipts[key] = (fingerprint, result.get("isError", False), result["content"][0]["text"])
    return result
