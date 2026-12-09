"""Tests for ZMQ PULL drain-newest freshness (§2.2)."""

from __future__ import annotations

import json
import time

import zmq

from cv_node.capture import drain_newest_multipart


def test_drain_newest_multipart_discards_older_and_never_mixes() -> None:
    ctx = zmq.Context.instance()
    pull = ctx.socket(zmq.PULL)
    push = ctx.socket(zmq.PUSH)
    pull.setsockopt(zmq.RCVHWM, 16)
    pull.setsockopt(zmq.LINGER, 0)
    push.setsockopt(zmq.LINGER, 0)
    port = pull.bind_to_random_port("tcp://127.0.0.1")
    push.connect(f"tcp://127.0.0.1:{port}")

    for idx in range(1, 6):
        meta = json.dumps({"seq": idx}).encode("utf-8")
        jpeg = f"jpeg_{idx}".encode("utf-8")
        push.send_multipart([meta, jpeg])

    # Malformed trailing single-part message must not corrupt the valid newest pair
    push.send_multipart([b"incomplete"])
    time.sleep(0.05)

    pair = drain_newest_multipart(pull)
    assert pair is not None
    meta, jpeg = pair
    assert meta["seq"] == 5
    assert jpeg == b"jpeg_5"

    push.close(linger=0)
    pull.close(linger=0)
