"""Run with python -m unittest discover -s tests. No console or credentials needed."""
import base64
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
import vita_mcp as server

cli = server.cli
controls = server.controls
BLACK = (1, 1, bytes(4))
RED = (1, 1, bytes([255, 0, 0, 255]))


class Controls(unittest.TestCase):
    def setUp(self):
        for target, attr, value in [(server, "HOST", "test.invalid"), (cli, "line", None),
                                    (cli, "capture", None), (controls.time, "sleep", None)]:
            p = patch.object(target, attr) if value is None else patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        controls._receipts.clear()
        self.addCleanup(controls._receipts.clear)

    def test_validate_entire_plan_before_first_input(self):
        for bad in [{}, {"button": "foo"}, {"button": "l+"}, {"x": 960, "y": 2},
                    {"x": 0, "button": "ps"}, {"ly": -1}, {"ry": 256}, {"lx": True},
                    {"wait_ms": 0}, {"button": "cross", "hold_ms": 15}, {"wait_ms": 10001},
                    {"x1": 1, "x2": 1, "y1": 1}, {"wait_for_screen_change": False},
                    {"wait_for_screen_change": True, "min_change_percent": 0}]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Step 2"):
                server.call("vita_sequence", {"actions": [{"button": "down"}, bad]})
        cli.line.assert_not_called()
        cli.capture.assert_not_called()

    def test_limits(self):
        for arg in [{"actions": []}, {"actions": [{"wait_ms": 1}] * 33},
                    {"actions": [{"wait_ms": 10000}] * 4}, {"actions": [{"lx": 12}], "settle_ms": 3001},
                    {"actions": [{"ly": 5}], "return_screenshot": "false"},
                    {"actions": [{"button": "up"}], "request_id": "id\n"}]:
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                server.call("vita_sequence", arg)
        cli.line.assert_not_called()

    def test_existing_inputs(self):
        cli.line.side_effect = ["OK hold", "OK hold", "OK touch rc=0x00000000", "OK swipe rc=0x00000000"]
        server.call("vita_press", {"buttons": ["L+cross", "l,cross"]})
        server.call("vita_tap", {"x": 959, "y": 543})
        server.call("vita_swipe", {"x1": 0, "y1": 0, "x2": 20, "y2": 30})
        self.assertEqual([x[0][1] for x in cli.line.call_args_list], [
            "hold 17408 100", "hold 17408 100", "touch 959 543 120", "swipe 0 0 20 30 400"])
        cli.capture.assert_not_called()

    def test_legacy_rejects_mixed_plan_but_keeps_sticks(self):
        cli.line.side_effect = ["ERR unknown command", "OK vita-agent-bridge 1.1 vakern=0x0330", "OK stick"]
        r = server.call("vita_sequence", {"actions": [{"button": "up"}, {"button": "l", "lx": 0}]})
        self.assertTrue(r["isError"])
        self.assertIn("lacks pad support", r["content"][0]["text"])
        server.call("vita_stick", {"rx": 255})
        self.assertEqual([x[0][1] for x in cli.line.call_args_list], ["caps", "status", "stick 128 128 255 128 100"])

    def test_pad_and_duplicate_receipt(self):
        cli.line.side_effect = ["OK caps pad", "OK pad"]
        args = {"button": "L+cross", "lx": 0, "ry": 255, "hold_ms": 200, "request_id": "test1"}
        self.assertEqual(server.call("vita_stick", args)["content"][0]["text"], "OK pad")
        self.assertIn("Duplicate", server.call("vita_stick", args)["content"][0]["text"])
        with self.assertRaises(ValueError):
            server.call("vita_stick", dict(args, lx=127))
        self.assertEqual(cli.line.call_count, 2)
        cli.line.assert_called_with("test.invalid", "pad 17408 0 128 128 255 200")

    def test_interrupted_input_never_replayed(self):
        cli.line.side_effect = ["OK hold", TimeoutError()]
        args = {"buttons": ["up", "down", "cross"], "request_id": "lost"}
        for _ in range(2):
            r = server.call("vita_press", args)
            self.assertTrue(r["isError"])
            self.assertIn("Step 2", r["content"][0]["text"])
            self.assertIn("may have run", r["content"][0]["text"])
        self.assertEqual(cli.line.call_count, 2)

    def test_recover_observation_without_repeating_input(self):
        cli.line.return_value = "OK hold"
        cli.capture.side_effect = [ConnectionResetError(), TimeoutError(), (RED, None, None)]
        result = server.call("vita_press", {"buttons": ["up"], "return_screenshot": True})
        self.assertEqual(result["content"][1]["mimeType"], "image/png")
        self.assertEqual(cli.capture.call_count, 3)
        cli.line.assert_called_once()

    def test_wrong_ack_stops_sequence(self):
        cli.line.return_value = "OK touch rc=0xFFFFFFFF"
        result = server.call("vita_sequence", {"actions": [{"x": 1, "y": 1}, {"button": "cross"}]})
        self.assertTrue(result["isError"])
        cli.line.assert_called_once()
        cli.capture.assert_not_called()

    def test_auth_failure_does_not_retry(self):
        cli.line.return_value = "ERR auth"
        with self.assertRaisesRegex(ValueError, "ERR auth"):
            server.call("vita_capabilities", {})
        cli.line.assert_called_once()

    def test_detect_immediate_change_across_pause(self):
        def press(*args):
            self.assertEqual(cli.capture.call_count, 1)
            return "OK hold"
        cli.line.side_effect = press
        cli.capture.side_effect = [(BLACK, None, None), (RED, None, None)]
        actions = [{"button": "up"}, {"wait_ms": 20}, {"wait_for_screen_change": True}]
        r = server.call("vita_sequence", {"actions": actions, "settle_ms": 0})
        self.assertIn("100.00%", r["content"][0]["text"])
        self.assertEqual(base64.b64decode(r["content"][1]["data"]), cli.png_bytes(*RED))
        self.assertEqual(cli.capture.call_count, 2)

    def test_screen_threshold_ignores_alpha_and_noise(self):
        self.assertEqual(controls.changed_percent(BLACK, (1, 1, bytes([23, 0, 0, 255]))), 0)
        self.assertEqual(controls.changed_percent((2, 1, bytes(8)), (2, 1, bytes([24]) + bytes(7))), 50)

    def test_standalone_wait_does_not_send_input(self):
        cli.capture.side_effect = [(BLACK, None, None), (BLACK, None, None), (RED, None, None)]
        result = server.call("vita_wait_for_change", {"return_screenshot": False})
        self.assertEqual(result["content"], [{"type": "text", "text": "OK change 100.00%"}])
        cli.line.assert_not_called()

    def test_cli_pad_boundaries(self):
        cli.line.return_value = "OK pad"
        with patch("builtins.print"):
            self.assertEqual(cli.main(["--host", "test.invalid", "pad", "l", "0", "128", "255", "0", "16"]), 0)
        with self.assertRaises(SystemExit):
            cli.main(["--host", "test.invalid", "pad", "l", "256", "0", "0", "0", "100"])
        cli.line.assert_called_once_with("test.invalid", "pad 1024 0 128 255 0 16")

    def test_change_deadline_stops_next_input(self):
        cli.capture.return_value = (BLACK, None, None)
        with patch.object(controls.time, "monotonic", return_value=0) as now:
            controls.time.sleep.side_effect = lambda duration: setattr(now, "return_value", now.return_value + duration)
            r = server.call("vita_sequence", {"actions": [
                {"wait_for_screen_change": True, "timeout_ms": 100}, {"button": "cross"}]})
        self.assertTrue(r["isError"])
        self.assertIn("100 ms", r["content"][0]["text"])
        cli.line.assert_not_called()


if __name__ == "__main__":
    unittest.main()
