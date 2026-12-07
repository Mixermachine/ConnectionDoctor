"""Gate 1, over real sockets: a request sent from a client port comes back to that same port.

The unit tests use a recording fake, which proves the reply is *built* correctly. This proves the
wiring: the reply leaves the very socket the request arrived on, so a client behind a NAT sees it —
a reply from any other source port would be dropped by the mapping the client created, and the
tool would report downlink silence that never existed.

Thread mode is used deliberately: it is the cross-platform path (Windows cannot ``add_reader``) and
it exercises the per-iteration drain hook rather than the selector callback.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from src.analysis.counters import BucketCounter, InstrumentLedger
from src.services.manager import SessionService
from src.services.sessions import Admission, ModeRequest
from src.state import InstrumentState
from src.storage.db import init_db
from src.storage.writer import Writer
from src.udp.echo import EchoSender
from src.udp.pinning import PinTable
from src.udp.protocol import MsgType, Packet, decode, encode
from src.udp.receiver import Ingest, ReceiverLoop
from src.udp.rings import RingSet

KEY = b"loopback-echo-key" * 2


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def wait_for_echo(client: socket.socket, timeout: float = 3.0) -> bytes | None:
    """Read one datagram without blocking the event loop.

    On Windows a datagram sent to a closed UDP port comes back as ``ConnectionResetError``
    (WSAECONNRESET, from the ICMP port-unreachable), *not* as silence. Distinguishing that from real
    downlink silence matters for the matrix harness: "the server refused" and "the reply never
    arrived" are different findings. Here it simply means nothing was echoed.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            data, _ = client.recvfrom(4096)
            return data
        except ConnectionResetError:
            return None
        except (BlockingIOError, socket.timeout):
            await asyncio.sleep(0.02)
    return None


@pytest.fixture()
async def echoed(tmp_path):
    db_path = str(tmp_path / "cd.sqlite3")
    init_db(db_path).close()
    writer = Writer(db_path, flush_interval_ms=20)
    writer.start()

    admission = Admission(max_sessions_global=2)
    admission.arm(ttl_s=600, max_sessions=1, byte_budget=10**9, allowed_modes=("audio",))
    service = SessionService(admission=admission, writer=writer, master_key=KEY)
    payload, status = service.request_session(
        device_label="loopback",
        client_id=1,
        modes=[ModeRequest(name="audio", families=("v4",), rate_hz=20, pkt_size=160)],
        duration_s=60,
    )
    assert status == 201, payload
    session = service.session(payload["session_id"])
    assert session is not None

    state = InstrumentState()
    echo = EchoSender(state=state)
    ingest = Ingest(
        service=service,
        rings=RingSet(),
        pins=PinTable(),
        counters=BucketCounter(writer=writer),
        state=state,
        ledger=InstrumentLedger(writer=writer),
        echo=echo,
    )
    ingest.track(session)

    port = free_udp_port()
    receiver = ReceiverLoop(
        ingest=ingest, host="127.0.0.1", port=port, v6_enabled=False, mode="thread", echo=echo
    )
    receiver.start()

    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.bind(("127.0.0.1", 0))
    client.setblocking(False)

    try:
        yield {
            "session": session,
            "session_id": payload["session_id"],
            "ingest": ingest,
            "echo": echo,
            "receiver": receiver,
            "client": client,
            "port": port,
        }
    finally:
        client.close()
        receiver.stop()
        writer.stop()


def send(client: socket.socket, port: int, session, seq: int, payload: bytes = b"a" * 160) -> None:
    wire = encode(
        Packet(
            msg_type=MsgType.DATA,
            session_id=session.session_id,
            seq=seq,
            stream_id=1,
            nonce=3,
            send_ts_ns=1_700_000_000_000_000_000 + seq,
            payload=payload,
        ),
        session.key,
    )
    client.sendto(wire, ("127.0.0.1", port))


async def test_the_reply_arrives_on_the_clients_own_port(echoed) -> None:
    client, port, session = echoed["client"], echoed["port"], echoed["session"]
    send(client, port, session, seq=1)

    # From the client's perspective: it gets a datagram back, from the port it sent to.
    data = await wait_for_echo(client)
    assert data is not None, "no echo arrived: the downlink is not wired to the receive socket"

    reply = decode(data, session.key)
    assert reply.is_echo
    assert reply.seq == 1
    assert reply.send_ts_ns == 1_700_000_000_000_000_001
    assert reply.payload == b"a" * 160
    assert reply.trailer is not None
    assert echoed["echo"].stats["echo_tx"] >= 1


async def test_the_uplink_is_still_counted_exactly_once(echoed) -> None:
    client, port, session = echoed["client"], echoed["port"], echoed["session"]
    for seq in range(1, 11):
        send(client, port, session, seq=seq)
        await asyncio.sleep(0.02)

    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        report = echoed["ingest"].session_report(echoed["session_id"])
        if report["streams"] and report["streams"][0]["rx_total"] >= 10:
            break
        await asyncio.sleep(0.02)

    report = echoed["ingest"].session_report(echoed["session_id"])
    assert report["streams"][0]["rx_total"] == 10
    assert echoed["ingest"].stats.accepted == 10
    # Echo is additive: it must not inflate or suppress the uplink count.
    assert echoed["echo"].stats["echo_offered"] == 10


async def test_a_stopped_receiver_sends_no_more_echoes(echoed) -> None:
    client, port, session = echoed["client"], echoed["port"], echoed["session"]
    send(client, port, session, seq=1)
    assert await wait_for_echo(client) is not None

    echoed["receiver"].stop()
    echoed["echo"].close()
    send(client, port, session, seq=2)
    assert await wait_for_echo(client, timeout=0.6) is None, "a stopped session must go quiet"
