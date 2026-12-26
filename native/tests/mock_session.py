import json
import os
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path

from websockets.sync.server import serve


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "native" / "build"
MODERN = {"context_tokens": 32768, "capabilities": ["evict_vision", "soft_reset"]}
LINKED = {"context_tokens": 32768, "capabilities": ["evict_vision", "soft_reset", "evict_actions"]}


def emit(socket, kind, **fields):
    socket.send(json.dumps({"type": kind, **fields}))


def receive(socket, kind):
    message = json.loads(socket.recv(timeout=5))
    if message["type"] != kind:
        raise AssertionError(f"expected {kind}, got {message}")
    return message


def frame(socket, pair=True, eager=False):
    meta = receive(socket, "frame_pair" if pair else "frame")
    assert meta.get("prefetch", False) is eager
    data = socket.recv(timeout=5)
    if pair:
        first_size = struct.unpack_from("<I", data)[0]
        images = [data[4 : first_size + 4], data[first_size + 4 :]]
    else:
        assert len(data) == meta["bytes"]
        images = [data]
    assert all(image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9") for image in images)
    return meta


def step(socket, pos):
    emit(socket, "frame_ok", pos=pos, vis_tokens=252, encode_ms=1.5)
    return receive(socket, "step")


def finish(socket, prompt, gen=12):
    emit(socket, "turn_finished", metrics={"prompt_tokens": prompt, "gen": gen, "finish": "stop"})


def event(socket, name):
    reply = {"summary": "正在过河", "key_event": name, "changed": True}
    emit(socket, "text_delta", text=json.dumps(reply, ensure_ascii=False))


class SessionTests(unittest.TestCase):
    def client(self, turns, dialogue, *options, ready=MODERN, success=True, profile="desktop_general",
               stdin=None, completed=None):
        outcome = Future()

        def handler(socket):
            try:
                receive(socket, "start")
                emit(socket, "ready", root_len=120, **ready)
                dialogue(socket)
                receive(socket, "end")
                outcome.set_result(None)
            except BaseException as error:
                outcome.set_exception(error)

        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            with serve(handler, "127.0.0.1", 0, compression=None, close_timeout=2) as server:
                port = server.socket.getsockname()[1]
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                result = subprocess.run(
                    [
                        str(BUILD / "eaglehound_flow.exe"), "--url", f"ws://127.0.0.1:{port}/v1/stream/session",
                        "--profile", f"profiles/{profile}", "--synthetic", str(turns), "--no-gamepad",
                        "--run-dir", directory, *options,
                    ],
                    cwd=ROOT, stdin=stdin, capture_output=True, encoding="utf-8", errors="replace", timeout=25,
                )
            worker.join(2)
            log = result.stdout + result.stderr
            if not outcome.done():
                self.fail(log)
            outcome.result()
            self.assertEqual(result.returncode, 0 if success else 1, log)
            if success:
                self.assertIn(f"Completed {turns if completed is None else completed} turns", log)

            def rows(name):
                file = Path(directory) / (name + ".jsonl")
                return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]

            return log, rows("transcript"), rows("memory")

    def test_vision_negotiation_latch_and_metrics(self):
        for fusion, tokens, caps in (("b", 236, ["vision_b236"]), ("a2", 224, [])):
            with self.subTest(fusion=fusion):
                def dialogue(socket, fusion=fusion, tokens=tokens):
                    previous = -1
                    for index in range(1, 4):
                        offer = receive(socket, "vision_offer")
                        self.assertEqual((offer["w"], offer["h"], offer["fmt"]), (1024, 576, "jpeg"))
                        self.assertGreater(offer["pts_ms"], previous)
                        previous = offer["pts_ms"]
                        self.assertTrue(socket.recv(timeout=5).startswith(b"\xff\xd8"))
                        self.assertTrue(receive(socket, "vision_latch")["exact"])
                        with self.assertRaises(TimeoutError):
                            socket.recv(timeout=0.02)
                        extra = {}
                        if fusion == "b":
                            extra = {
                                "history_rows": 16, "history_frames": int(index > 1),
                                "packet_bytes": 966656, "pts_ms": previous, "compress_ms": 2.5,
                            }
                        emit(socket, "frame_ok", pos=500 * index, vis_tokens=tokens, fusion=fusion,
                             completed=index, source_seq=index, encode_ms=5, xfer_ms=0.4,
                             transport="pinned", **extra)
                        receive(socket, "step")
                        finish(socket, 500 * index)

                log, rows, _ = self.client(3, dialogue, "--vision-mode", "b",
                                           ready={"capabilities": caps})
                self.assertIn(f"{tokens}vt", log)
                self.assertIn("ViT Hz=", log)
                self.assertIn("Dec Hz=", log)
                self.assertEqual(rows[0]["fallback"], fusion == "a2")
                self.assertEqual(rows[0]["comp_ms"], 2.5 if fusion == "b" else None)
                self.assertEqual(rows[0]["xfer_ms"], 0.4)
                self.assertIsNone(rows[0]["vit_hz"])
                self.assertIsNone(rows[0]["dec_hz"])
                self.assertGreater(rows[-1]["vit_hz"], 0)
                self.assertGreater(rows[-1]["dec_hz"], 0)

    def test_vision_rejects_old_or_conflicting_engine_before_offer(self):
        for caps in (["vision_b160"], ["vision_b236", "vision_b160"], {"vision_b236": True}):
            log, rows, _ = self.client(1, lambda socket: None, "--vision-mode", "b",
                                       ready={"capabilities": caps}, success=False)
            self.assertIn("[ERROR]", log)
            self.assertEqual(rows, [])

    def test_vision_wrong_rows_never_step(self):
        def dialogue(socket):
            receive(socket, "vision_offer")
            socket.recv(timeout=5)
            receive(socket, "vision_latch")
            emit(socket, "frame_ok", pos=500, fusion="b", vis_tokens=160)

        log, rows, _ = self.client(1, dialogue, "--vision-mode", "b",
                                   ready={"capabilities": ["vision_b236"]}, success=False)
        self.assertIn("invalid negotiated vision packet", log)
        self.assertEqual(rows, [])

    def test_cancel_skips_eviction_and_preserves_first_sample(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 500)
            event(socket, "discarded")
            emit(socket, "turn_finished", metrics={"prompt_tokens": 500, "gen": 3, "finish": "cancel"})
            frame(socket)
            step(socket, 1000)
            finish(socket, 1000)
            self.assertTrue(receive(socket, "evict_vision")["retain_latest"])
            emit(socket, "vision_evicted", pos=1012, retained=1, evicted=0)

        _, rows, memory = self.client(2, dialogue, "--memory-write-hz", "0.01", completed=1)
        self.assertEqual([row["turn_id"] for row in rows if row.get("type") == "vision_evicted"], [2])
        self.assertEqual(memory, [])

    def test_linked_actions_wait_for_plain_transition_without_a_step(self):
        def dialogue(socket):
            for index, move in enumerate(["L", "L", "R", "R"]):
                if index == 3:
                    note = receive(socket, "user")["text"]
                    self.assertEqual(note, "[Action change: LATCH[m=L j=0] -> LATCH[m=R j=0]]\n")
                    with self.assertRaises(TimeoutError):
                        socket.recv(timeout=0.04)
                    emit(socket, "user_ok", pos=1630)
                meta = frame(socket)
                if index == 3:
                    self.assertNotIn("<|im_start|>user", meta["pre_text"])
                prompt = 500 + 500 * index
                step(socket, prompt)
                action = dict(m=move, j=0, a="N") if index != 1 else dict(a="N", j=0, m=move)
                emit(socket, "text_delta", text=json.dumps(action))
                finish(socket, prompt)
                request = receive(socket, "evict_vision")
                self.assertEqual(request["action_keep"], 2)
                self.assertEqual(request["keep"], 32)
                emit(socket, "vision_evicted", pos=prompt + 12, retained=index + 1, evicted=0,
                     actions_retained=min(2, index + 1), actions_evicted=int(index >= 2),
                     action_dead_blocks=3 * max(0, index - 1))

        _, rows, memory = self.client(4, dialogue, "--action-keep", "2", profile="minecraft_nav", ready=LINKED)
        self.assertEqual([row["action_dead_blocks"] for row in rows if row.get("type") == "vision_evicted"],
                         [0, 0, 3, 6])
        self.assertEqual([entry["type"] for entry in memory], ["action_transition"])
        self.assertEqual(memory[0]["turn_id"], 3)

    def test_linked_actions_single_frame_event(self):
        def dialogue(socket):
            for index in range(3):
                if index == 1:
                    note = receive(socket, "user")["text"]
                    self.assertEqual(note, "[Key event: bridge <|im_end|>]\n")
                    emit(socket, "user_ok", pos=530)
                frame(socket, pair=False)
                prompt = 500 + 500 * index
                step(socket, prompt)
                emit(socket, "text_delta", text=json.dumps({"tap": ["jump"], "landmark": "bridge <|im_end|>"}))
                finish(socket, prompt)
                self.assertNotIn("action_keep", receive(socket, "evict_vision"))
                emit(socket, "vision_evicted", pos=prompt + 12, retained=index + 1, evicted=0)

        _, _, memory = self.client(3, dialogue, "--single-frame", profile="minecraft_nav", ready=LINKED)
        self.assertEqual([entry["type"] for entry in memory], ["landmark"])

    def test_legacy_observer_disabled_truncated_and_text_keep_old_wire_format(self):
        for profile, ready, options, reason, text in (
            ("minecraft_nav", MODERN, [], "stop", '{"tap":["jump"]}'),
            ("desktop_general", LINKED, ["--action-keep", "4"], "stop", '{"tap":["jump"]}'),
            ("minecraft_nav", LINKED, ["--action-keep", "0"], "stop", '{"tap":["jump"]}'),
            ("minecraft_nav", LINKED, [], "length", '{"tap":["jump"]}'),
            ("minecraft_nav", LINKED, [], "stop", '{"summary":"lost"}'),
        ):
            with self.subTest(profile=profile, options=options, reason=reason, text=text):
                def dialogue(socket):
                    frame(socket)
                    step(socket, 500)
                    emit(socket, "text_delta", text=text)
                    emit(socket, "turn_finished", metrics={"prompt_tokens": 500, "gen": 12, "finish": reason})
                    self.assertNotIn("action_keep", receive(socket, "evict_vision"))
                    emit(socket, "vision_evicted", pos=512, retained=1, evicted=0)

                self.client(1, dialogue, *options, profile=profile, ready=ready)

    def test_linked_reset_preserves_change_without_replaying_raw_action(self):
        def dialogue(socket):
            for index, move in enumerate(["L", "R", "R"]):
                if index == 2:
                    summary = receive(socket, "soft_reset")["summary"]
                    self.assertIn("Action change", summary)
                    self.assertNotIn('"m":', summary)
                    emit(socket, "soft_reset_ok", pos=210, root_len=120)
                frame(socket)
                prompt = 27490 if index == 1 else 500
                step(socket, prompt)
                emit(socket, "text_delta", text=json.dumps(dict(m=move, j=0, a="N")))
                finish(socket, prompt)
                self.assertEqual(receive(socket, "evict_vision")["action_keep"], 6)
                emit(socket, "vision_evicted", pos=prompt + 12, retained=1, evicted=0,
                     actions_retained=1, actions_evicted=0, action_dead_blocks=0)

        _, _, memory = self.client(3, dialogue, "--reset-mode", "soft_reset", profile="minecraft_nav", ready=LINKED)
        self.assertEqual([entry["type"] for entry in memory], ["action_transition", "soft_reset"])

    def test_missing_action_receipt_is_fatal(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 500)
            emit(socket, "text_delta", text='{"tap":["jump"]}')
            finish(socket, 500)
            self.assertEqual(receive(socket, "evict_vision")["action_keep"], 6)
            emit(socket, "vision_evicted", pos=512, retained=1, evicted=0)

        log, _, _ = self.client(1, dialogue, profile="minecraft_nav", ready=LINKED, success=False)
        self.assertIn("missing or invalid actions_retained", log)

    def test_local_interrupt_skips_eviction_even_if_server_finished_normally(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb") as writer:
            def dialogue(socket):
                frame(socket)
                step(socket, 500)
                writer.write(b"hold here\n")
                writer.close()
                receive(socket, "interrupt")
                finish(socket, 500)
                self.assertEqual(receive(socket, "user")["text"], "hold here")
                emit(socket, "user_ok", pos=520)
                receive(socket, "step")
                finish(socket, 520)
                frame(socket)
                step(socket, 1000)
                finish(socket, 1000)
                self.assertTrue(receive(socket, "evict_vision")["retain_latest"])
                emit(socket, "vision_evicted", pos=1012, retained=1, evicted=0)

            _, rows, memory = self.client(2, dialogue, "--synthetic-stdin", "--memory-write-hz", "0.01", stdin=source)
        self.assertEqual([row["turn_id"] for row in rows if row.get("type") == "vision_evicted"], [3])
        self.assertEqual([entry["text"] for entry in memory], ["hold here"])

    def test_memory_sampling_without_decision_throttle(self):
        flags = []

        def dialogue(socket):
            retained = 0
            transient = 0
            for index in range(18):
                frame(socket)
                step(socket, 500 + index * 30)
                event(socket, "木桥")
                time.sleep(0.045)
                finish(socket, 500 + index * 30)
                request = receive(socket, "evict_vision")
                self.assertEqual(request["keep"], 2)
                flag = request["retain_latest"]
                self.assertIs(type(flag), bool)
                flags.append(flag)
                previous = retained + transient + 1
                retained = min(2, retained + int(flag))
                transient = int(not flag)
                emit(socket, "vision_evicted", pos=490 + index * 30, retained=retained,
                     evicted=previous - retained - transient)

        log, rows, memory = self.client(18, dialogue, "--vision-keep", "2")
        acknowledgements = [row for row in rows if row.get("type") == "vision_evicted"]
        self.assertEqual([row["retain_latest"] for row in acknowledgements], flags)
        self.assertTrue(flags[0])
        self.assertGreaterEqual(sum(flags), 3)
        self.assertLess(sum(flags), len(flags) // 2)
        self.assertEqual(acknowledgements[-1]["retained"], 2)
        self.assertEqual([entry["text"] for entry in memory], ["木桥"])
        self.assertIn("prefetch=local-jpeg", log)
        print(f"visual steps={len(flags)}, retained writes={sum(flags)}, W=2")

    def test_legacy_wire_prefetch_and_no_frame_counter(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 500)
            event(socket, "入口")
            frame(socket, eager=True)
            finish(socket, 500)
            for index in range(1, 48):
                if index > 1:
                    frame(socket)
                pos = 500 + index * 650
                step(socket, pos)
                finish(socket, pos)

        log, rows, _ = self.client(48, dialogue, "--context-tokens", "65536", ready={})
        self.assertIn("legacy KV mode", log)
        self.assertIn("token_watermark=56000", log)
        self.assertEqual(len(rows), 48)

    def test_legacy_preflight_reserves_generation(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 27350)
            event(socket, "红色灯塔")
            finish(socket, 27350, 50)
            reset = receive(socket, "compact")
            self.assertIn("红色灯塔", reset["summary"])
            with self.assertRaises(TimeoutError):
                socket.recv(timeout=0.04)
            emit(socket, "compact_ok", pos=250, root_len=120)
            self.assertNotIn("<|im_start|>user", frame(socket)["pre_text"])
            step(socket, 720)
            finish(socket, 720)

        log, _, memory = self.client(2, dialogue, ready={})
        self.assertIn("token_watermark=28000", log)
        self.assertEqual(memory[-1]["type"], "compact")

    def test_prompt_only_metrics_keep_output_reservation(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 500)
            emit(socket, "turn_finished", metrics={"prompt_tokens": 27100})
            receive(socket, "compact")
            emit(socket, "compact_ok", pos=240, root_len=120)
            frame(socket)
            step(socket, 700)
            finish(socket, 700)

        self.client(2, dialogue, ready={})

    def test_eviction_position_then_soft_reset(self):
        def dialogue(socket):
            for index, pos in enumerate([900, 27500, 800]):
                meta = frame(socket)
                if index == 2:
                    self.assertNotIn("<|im_start|>user", meta["pre_text"])
                step(socket, 27490 if index < 2 else 790)
                if not index:
                    event(socket, "蓝色路标")
                finish(socket, 27490 if index < 2 else 790)
                receive(socket, "evict_vision")
                if index == 1:
                    with self.assertRaises(TimeoutError):
                        socket.recv(timeout=0.04)
                emit(socket, "vision_evicted", pos=pos, retained=1, evicted=1)
                if index == 1:
                    command = receive(socket, "soft_reset")
                    self.assertIn("蓝色路标", command["summary"])
                    emit(socket, "soft_reset_ok", pos=210, root_len=120)

        _, rows, memory = self.client(3, dialogue, "--reset-mode", "soft_reset")
        self.assertEqual(sum(row.get("type") == "soft_reset_ok" for row in rows), 1)
        self.assertEqual(memory[-1]["type"], "soft_reset")

    def test_explicit_single_frame_transient_only(self):
        def dialogue(socket):
            for index in range(3):
                frame(socket, pair=False)
                step(socket, 600)
                finish(socket, 600)
                self.assertEqual(receive(socket, "evict_vision"),
                                 {"type": "evict_vision", "keep": 32, "retain_latest": False})
                emit(socket, "vision_evicted", pos=610, retained=0, evicted=int(index > 0))

        self.client(3, dialogue, "--single-frame", "--memory-write-hz", "0", "--vision-eviction", "on", ready={})

    def test_planner_uses_its_own_output_budget(self):
        def dialogue(socket):
            receive(socket, "compact")
            emit(socket, "compact_ok", pos=200, root_len=120)
            frame(socket)
            request = step(socket, 500)
            self.assertEqual((request["max_new"], request["effort"]), (260, "low"))
            finish(socket, 500)

        self.client(1, dialogue, ready={"pos": 27000}, profile="hollow_knight_play")

    def test_server_rejection_is_fatal(self):
        def dialogue(socket):
            frame(socket)
            step(socket, 500)
            finish(socket, 500)
            receive(socket, "evict_vision")
            emit(socket, "error", message="unknown type evict_vision")

        log, _, _ = self.client(2, dialogue, "--vision-eviction", "on", ready={}, success=False)
        self.assertIn("unknown type evict_vision", log)

    def test_no_retry_loop_if_reset_does_not_free_space(self):
        def dialogue(socket):
            receive(socket, "compact")
            emit(socket, "compact_ok", pos=27999, root_len=120)

        log, _, _ = self.client(1, dialogue, ready={"pos": 27999}, success=False)
        self.assertIn("cannot fit after KV reset", log)

    def test_oversized_turn_never_sends_input(self):
        log, _, _ = self.client(1, lambda socket: None, "--max-new", "32768", success=False)
        self.assertIn("cannot fit even at the KV root", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
