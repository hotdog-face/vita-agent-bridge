"""Exercise the actual stdio process and TCP framing against a loopback fixture."""
import base64
import json
import os
from pathlib import Path
import socketserver
import struct
import subprocess
import sys
import threading
import unittest

MCP = Path(__file__).resolve().parents[1] / "mcp"
TOKEN = "a" * 64
HEADER = struct.Struct("<4sIIIII")
EMPTY = HEADER.pack(b"VSHT", 0, 0, 0, 0, 0)
PIXEL = HEADER.pack(b"VSHT", 1, 1, 1, 0, 4) + bytes([0, 100, 50, 255])


class Fixture(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        line = self.rfile.readline(512).decode("ascii").rstrip("\n")
        prefix = "AUTH " + TOKEN + " "
        self.server.commands.append(line[len(prefix):] if line.startswith(prefix) else "bad auth")
        if self.server.replies:
            self.wfile.write(self.server.replies.pop(0))


class Stdio(unittest.TestCase):
    def invoke(self, calls, replies, expected):
        requests = [{"method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                    {"method": "tools/list"}]
        requests.extend({"method": "tools/call", "params": {"name": name, "arguments": args}}
                        for name, args in calls)
        requests.append({"method": "ping"})
        lines = [json.dumps(dict(r, jsonrpc="2.0", id=i)) for i, r in enumerate(requests)]
        lines.insert(1, '{"jsonrpc":"2.0","method":"notifications/initialized"}')
        command = ("import sys\nsys.path.insert(0,sys.argv[1])\nimport vita_mcp as m\n"
                   "m.cli.PORT=int(sys.argv[2])\nm.main()")
        with socketserver.TCPServer(("127.0.0.1", 0), Fixture) as tcp:
            tcp.commands, tcp.replies = [], list(replies)
            worker = threading.Thread(target=tcp.serve_forever, args=(.02,), daemon=True)
            worker.start()
            try:
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", command, str(MCP), str(tcp.server_address[1])],
                    input=("\n".join(lines) + "\n").encode(), capture_output=True, timeout=15,
                    env=dict(os.environ, VITA_HOST="127.0.0.1", VITA_TOKEN=TOKEN), check=True)
            finally:
                tcp.shutdown()
                worker.join()
            self.assertEqual(tcp.commands, expected)
            self.assertEqual(tcp.replies, [])
        out = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([msg["id"] for msg in out], list(range(len(requests))))
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
        tools = [t["name"] for t in out[1]["result"]["tools"]]
        self.assertEqual(len(tools), len(set(tools)))
        self.assertTrue({"vita_stick", "vita_sequence", "vita_capabilities", "vita_wait_for_change"} <= set(tools))
        self.assertEqual(out[-1]["result"], {})
        return [r["result"] for r in out[2:-1]]

    def test_partial_ack_and_invalid_input_leave_service_alive(self):
        args = {"buttons": ["up"], "request_id": "once"}
        a, b, c, d = self.invoke(
            [("vita_press", {"buttons": ["unknown"]}), ("vita_press", args),
             ("vita_press", args), ("vita_status", {})],
            [b"OK hold", b"OK vita-agent-bridge 1.1 test\n"], ["hold 16 100", "status"])
        self.assertTrue(all(x["isError"] for x in (a, b, c)))
        self.assertIn("may have run", b["content"][0]["text"])
        self.assertIn("Duplicate", c["content"][0]["text"])
        self.assertIn("OK vita-agent-bridge", d["content"][0]["text"])

    def test_retry_truncated_image_without_replaying_pad(self):
        result, = self.invoke(
            [("vita_sequence", {"actions": [{"button": "square", "ly": 255}], "settle_ms": 0})],
            [b"OK caps pad\n", b"OK pad\n", PIXEL[:-1], PIXEL + EMPTY],
            ["caps", "pad 32768 128 255 128 128 100", "shot half", "shot half"])
        text, image = result["content"]
        self.assertEqual(text["text"], "OK pad")
        self.assertTrue(base64.b64decode(image["data"]).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_invalid_frame_size_is_rejected(self):
        result, = self.invoke([("vita_screenshot", {})],
                              [HEADER.pack(b"VSHT", 1, 1, 1, 0, 0xFFFFFFFF)], ["shot"])
        self.assertTrue(result["isError"])
        self.assertIn("dimensions", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
