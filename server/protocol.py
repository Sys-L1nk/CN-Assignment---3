"""F1/F2: message framing and helpers shared by both servers.

Frame = 4-byte big-endian length N, then N bytes of UTF-8 JSON.
Client frames are at most 16 KiB, server frames at most 1 MiB.
"""
import json
import struct

HEADER = struct.Struct("!I")
MAX_CLIENT_FRAME = 16 * 1024
MAX_SERVER_FRAME = 1 << 20

REQUEST_TYPES = {"LOGIN", "RESUME", "GET_PAPER", "SAVE", "HEARTBEAT", "SUBMIT"}


class FrameTooLarge(Exception):
    pass


class BadMessage(Exception):
    pass


def encode(msg):
    data = json.dumps(msg, separators=(",", ":")).encode()
    if len(data) > MAX_SERVER_FRAME:
        raise FrameTooLarge(len(data))
    return HEADER.pack(len(data)) + data


def frame_length(header):
    n = HEADER.unpack(header)[0]
    if n > MAX_CLIENT_FRAME:
        raise FrameTooLarge(n)
    return n


def decode(body):
    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise BadMessage("not JSON") from e
    if not isinstance(msg, dict) or msg.get("type") not in REQUEST_TYPES:
        raise BadMessage("unknown type")
    if not isinstance(msg.get("seq"), int):
        raise BadMessage("seq must be an integer")
    return msg


def ack(seq, remaining_ms, **fields):
    return {"type": "ACK", "seq": seq, "remaining_ms": remaining_ms, **fields}


def err(seq, code, retry_after_ms=0):
    return {"type": "ERR", "seq": seq, "code": code, "retry_after_ms": retry_after_ms}


def make_paper(size_kb, questions=30):
    """A synthetic question paper of roughly size_kb kilobytes."""
    per_q = max(16, size_kb * 1024 // questions - 60)
    text = ("Explain the behaviour of TCP under the given conditions. " * (per_q // 56 + 1))[:per_q]
    return [{"qid": str(i), "text": text, "options": ["A", "B", "C", "D"]}
            for i in range(1, questions + 1)]
