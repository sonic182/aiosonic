"""In-process HTTP/2 server whose responses a test can hold back."""

import asyncio
import ssl
from contextlib import suppress
from typing import Callable, List, Optional, Tuple

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
from hyperframe.frame import DataFrame, Frame, PingFrame, RstStreamFrame, WindowUpdateFrame


class H2Server:
    """Serves ``/bytes/<size>``, ``/hold-headers``, ``/hold-body``, ``/hold-reset``, ``/queued``, ``/queued-open``
    and ``/stall``.

    The ``hold`` paths answer once ``release`` is set, ``/queued`` answers one request per ``answer`` and ``/stall``
    never reads the request body. A reset of an unfinished response is answered with DATA frames, like the ones that
    were already on the way. ``/overflow`` overflows the window of its stream, ``/flood`` sends PINGs without reading
    the replies and ``/ping-upload`` sends twenty for each frame of the request body, then answers it. ``/held-upload``
    stops crediting the stream of the request body, which only a bigger initial window lets end. ``/early-response``
    and ``/early-reset`` reset the stream before the request body ends, with and without a ``413`` response.
    ``/queued-open`` answers like ``/queued``, with a header that is not UTF-8 and without ending the response.
    ``/reset-after/<size>`` declares 100 bytes, sends ``size`` and resets the stream without an error;
    ``/cancel-after/<size>`` resets it with ``CANCEL``.
    """

    def __init__(self, max_streams: Optional[int] = None, window: Optional[int] = None):
        self.max_streams = max_streams
        self.window = window
        self.release = asyncio.Event()
        self.paths: List[str] = []
        self.resets: List[Tuple[int, int]] = []
        self.connections = 0
        self.tasks = set()
        self.queued: List[Callable[[], None]] = []

    async def __aenter__(self) -> "H2Server":
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain("tests/files/certs/server.cert", "tests/files/certs/server.key")
        context.set_alpn_protocols(["h2"])
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=context)
        self.url = f"https://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.server.close()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def open_connections(self) -> int:
        return sum(task.get_coro().__name__ == "_serve" for task in self.tasks)

    def abort(self) -> None:
        self.writer.transport.abort()

    def limit(self, max_streams: int) -> None:
        self.conn.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: max_streams})
        self.writer.write(self.conn.data_to_send())

    def initial_window(self, size: int) -> None:
        self.conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: size})
        self.writer.write(self.conn.data_to_send())

    def answer(self) -> None:
        self.queued.pop(0)()

    async def received(self, count: int) -> None:
        while len(self.paths) < count:
            await asyncio.sleep(0.01)

    def _track(self) -> None:
        task = asyncio.current_task()
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._track()
        self.connections += 1
        conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        conn.initiate_connection()
        if self.max_streams:
            conn.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: self.max_streams})
        if self.window:
            conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: self.window})
            conn.increment_flow_control_window(self.window)
        writer.write(conn.data_to_send())
        self.conn, self.writer = conn, writer
        pending, stalled, pinged, answered, frames = {}, set(), set(), set(), bytearray()

        def flush() -> None:
            for stream_id, body in list(pending.items()):
                try:
                    while body and (size := min(len(body), conn.local_flow_control_window(stream_id), 1000)) > 0:
                        conn.send_data(stream_id, body[:size], end_stream=size == len(body))
                        body = body[size:]
                except h2.exceptions.ProtocolError:
                    body = b""
                pending[stream_id] = body
                if not body:
                    del pending[stream_id]
            writer.write(conn.data_to_send())

        async def later(action: Callable[[], None]) -> None:
            self._track()
            await self.release.wait()
            try:
                action()
                flush()
            except h2.exceptions.ProtocolError:
                pass

        def respond(stream_id: int, body: bytes) -> None:
            conn.send_headers(stream_id, [(":status", "200")])
            pending[stream_id] = body

        def answer(stream_id: int) -> None:
            respond(stream_id, b"held")
            flush()

        def answer_open(stream_id: int) -> None:
            conn.send_headers(stream_id, [(":status", "200"), ("x-trace", b"\xff\xfe")])
            conn.send_data(stream_id, b"first ")
            flush()

        async def flood() -> None:
            self._track()
            writer.transport.pause_reading()
            pings = PingFrame(0, b"flooding").serialize() * 1000
            with suppress(ConnectionError, ssl.SSLError):
                for _ in range(200):
                    if writer.is_closing():
                        break
                    writer.write(pings)
                    await writer.drain()
                    await asyncio.sleep(0)  # the 3.10 drain() does not yield once the peer is gone

        def on_request(stream_id: int, path: str) -> None:
            self.paths.append(path)
            if path.startswith("/bytes/"):
                respond(stream_id, b"a" * int(path.rsplit("/", 1)[1]))
            elif path.startswith(("/reset-after/", "/cancel-after/")):
                conn.send_headers(stream_id, [(":status", "200"), ("content-length", "100")])
                conn.send_data(stream_id, b"a" * int(path.rsplit("/", 1)[1]))
                conn.reset_stream(stream_id, 0 if path.startswith("/reset") else 8)
            elif path == "/hold-headers":
                asyncio.ensure_future(later(lambda: respond(stream_id, b"held")))
            elif path == "/hold-body":
                conn.send_headers(stream_id, [(":status", "200")])
                conn.send_data(stream_id, b"first ")
                asyncio.ensure_future(later(lambda: conn.send_data(stream_id, b"last", end_stream=True)))
            elif path == "/hold-reset":
                asyncio.ensure_future(later(lambda: conn.reset_stream(stream_id, 2)))
            elif path == "/stall":
                stalled.add(stream_id)
            elif path == "/queued":
                self.queued.append(lambda: answer(stream_id))
            elif path == "/queued-open":
                self.queued.append(lambda: answer_open(stream_id))
            elif path == "/early-response":
                stalled.add(stream_id)
                conn.send_headers(stream_id, [(":status", "413")], end_stream=True)
                conn.reset_stream(stream_id, 0)
            elif path == "/early-reset":
                stalled.add(stream_id)
                conn.reset_stream(stream_id, 8)
            elif path == "/held-upload":
                conn.increment_flow_control_window(2**22)
                stalled.add(stream_id)
                answered.add(stream_id)
            elif path == "/overflow":
                frame = WindowUpdateFrame(stream_id, window_increment=2**31 - 1)
                writer.write(frame.serialize())
            elif path == "/flood":
                conn.send_headers(stream_id, [(":status", "200")])
                writer.write(conn.data_to_send())
                asyncio.ensure_future(flood())
            elif path == "/ping-upload":
                pinged.add(stream_id)

        preface = 24
        try:
            while data := await reader.read(65536):
                frames.extend(data)
                del frames[:preface]
                preface = 0
                while len(frames) >= 9:
                    frame, length = Frame.parse_frame_header(memoryview(bytes(frames[:9])))
                    if len(frames) < 9 + length:
                        break
                    if isinstance(frame, RstStreamFrame):
                        frame.parse_body(memoryview(bytes(frames[9 : 9 + length])))
                        self.resets.append((frame.stream_id, frame.error_code))
                        if frame.stream_id in pending:
                            writer.write(DataFrame(frame.stream_id, b"late").serialize() * 3)
                    del frames[: 9 + length]
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        on_request(event.stream_id, dict(event.headers)[b":path"].decode())
                    elif isinstance(event, h2.events.DataReceived) and event.stream_id not in stalled:
                        conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                        if event.stream_id in pinged:
                            for _ in range(20):
                                conn.ping(b"mid-body")
                    elif isinstance(event, h2.events.StreamEnded) and event.stream_id in pinged | answered:
                        respond(event.stream_id, b"uploaded")
                flush()
        except (ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.transport.abort()
