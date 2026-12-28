import asyncio
import gc
from contextlib import aclosing
from io import BytesIO, UnsupportedOperation
from pathlib import Path
from typing import IO, AsyncGenerator, AsyncIterator, Dict, List, Tuple

import pytest
from pytest_mock import MockerFixture

import aiosonic
from aiosonic.client import MultipartFile, _send_multipart
from aiosonic.connection import Connection
from aiosonic.exceptions import ConnectionDisconnected, StreamConsumed
from aiosonic.multipart import MultipartForm


def test_multipartform_uses_cryptographic_boundary(mocker):
    """Test MultipartForm uses a cryptographically secure boundary."""
    token_hex = mocker.patch("aiosonic.multipart.token_hex", return_value="a" * 32)

    form = MultipartForm()

    assert form.boundary == f"boundary-{'a' * 32}"
    token_hex.assert_called_once_with(16)


@pytest.mark.asyncio
async def test_multipartform_separates_file_content_from_boundary():
    form = MultipartForm()
    form.boundary = "test-boundary"
    form.add_field("file", BytesIO(b"ABC"), "test.bin")
    form.add_field("field", "value")

    body, _ = await form.get_body_size()

    assert b"ABC\r\n--test-boundary\r\n" in body


def _track_opens(mocker: MockerFixture) -> List[IO[bytes]]:
    handles: List[IO[bytes]] = []

    def tracked_open(*args: str) -> IO[bytes]:
        handles.append(open(*args))
        return handles[-1]

    mocker.patch("aiosonic.multipart.open", tracked_open, create=True)
    return handles


@pytest.mark.asyncio
@pytest.mark.parametrize("form_body", [True, False])
@pytest.mark.parametrize("read_data", [True, False])
async def test_interrupted_multipart_file(
    form_body: bool, read_data: bool, mocker: MockerFixture, tmp_path: Path
) -> None:
    """The two readers open path-backed files at different points in the body."""
    path = tmp_path / "bar.txt"
    path.write_bytes(b"bar")
    part = MultipartFile(str(path))
    headers: Dict[str, str] = {}

    async def build() -> AsyncIterator[bytes]:
        if not form_body:
            return await _send_multipart({"file": part}, "boundary", headers)
        form = MultipartForm()
        form.add_field("file", part)
        return form.get_buffer()

    opened = _track_opens(mocker)
    body = await build()
    async with aclosing(body):
        await anext(body)
        assert not opened
        assert b'filename="bar.txt"' in await anext(body)
        assert bool(opened) is not form_body
        if read_data:
            assert await anext(body) == path.read_bytes()
            assert not opened[0].closed
    assert bool(opened) is not (form_body and not read_data)
    assert all(handle.closed for handle in opened)
    path.write_bytes(b"a longer file")
    async with aclosing(await build()) as retry:
        sent = b"".join([chunk async for chunk in retry])
    assert path.read_bytes() in sent
    if not form_body:
        assert int(headers["Content-Length"]) == len(sent)


@pytest.mark.asyncio
async def test_add_file_keeps_eager_open_and_releases_unused_files(tmp_path: Path) -> None:
    path = tmp_path / "input.txt"
    form = MultipartForm()
    with pytest.raises(FileNotFoundError):
        form.add_file("file", str(path))
    path.write_bytes(b"first")
    form.add_file("file", str(path))
    handle = form.fields[0][1]
    assert not handle.closed
    with BytesIO(b"caller") as supplied:
        form.add_field("other", supplied)
        async with aclosing(form.get_buffer()) as body:
            await anext(body)
            assert b'filename="input.txt"' in await anext(body)
        assert handle.closed
        assert not supplied.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("form_body", [True, False])
@pytest.mark.parametrize("interrupted", [True, False])
async def test_supplied_file_lifetime(form_body: bool, interrupted: bool) -> None:
    """Previously open streams close on success and stay with the caller on interruption."""
    with BytesIO(b"data") as supplied:
        if form_body:
            form = MultipartForm()
            form.add_field("file", supplied, "file.txt")
            body = form.get_buffer()
        else:
            body = await _send_multipart({"file": MultipartFile(supplied)}, "boundary", {})
        async with aclosing(body):
            await anext(body)
            await anext(body)
            assert await anext(body) == b"data"
            if not interrupted:
                async for _ in body:
                    pass
        assert supplied.closed is not interrupted


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_multipart_cancel_waits_for_worker_before_closing(mocker: MockerFixture, read_fails: bool) -> None:
    """Close the active file only once the worker releases it, and the unused file immediately."""
    form = MultipartForm()
    form.add_file("first", "tests/files/bar.txt")
    form.add_file("second", "tests/files/bar.txt")
    first, second = (field[1] for field in form.fields)
    reading = asyncio.Event()
    loop = asyncio.get_running_loop()
    pending = loop.create_future()
    reported = mocker.patch.object(loop, "call_exception_handler")

    def submit(*args: object) -> asyncio.Future:
        reading.set()
        return pending

    mocker.patch("aiosonic.multipart.get_loop").return_value.run_in_executor.side_effect = submit
    task = asyncio.create_task(form.get_body_size())
    await asyncio.wait_for(reading.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not first.closed and not pending.done()
    assert second.closed
    if read_fails:
        pending.set_exception(OSError("late read failure"))
    else:
        pending.set_result(b"bar")
    await asyncio.sleep(0)
    assert first.closed
    pending = task = None
    gc.collect()
    reported.assert_not_called()


@pytest.mark.asyncio
async def test_multipart_preserves_read_error(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    class BrokenFile(BytesIO):
        def read(self, size: int = -1) -> bytes:
            raise ValueError("read failed")

        def close(self) -> None:
            super().close()
            raise OSError("close failed")

    part = BrokenFile()
    mocker.patch("aiosonic.multipart.open", return_value=part, create=True)
    form = MultipartForm()
    form.add_file("file", "input.txt")
    with pytest.raises(ValueError, match="read failed"):
        await form.get_body_size()
    assert part.closed
    assert "close failed" in caplog.text


@pytest.mark.asyncio
async def test_interrupted_send_closes_only_the_clients_multipart_generator(
    http_serv: str, mocker: MockerFixture, tmp_path: Path
) -> None:
    """A connection lost in the middle of a body closes what aiosonic opened, not the caller's generator."""
    payload = b"payload of the upload"
    path = tmp_path / "input.txt"
    path.write_bytes(payload)
    opened = _track_opens(mocker)
    write = Connection.write

    def lose_connection(connection: Connection, data: bytes) -> None:
        if payload in data:
            raise ConnectionDisconnected()
        write(connection, data)

    async def source() -> AsyncGenerator[bytes, None]:
        yield payload
        yield b"remaining"

    mocker.patch.object(Connection, "write", lose_connection)
    part = MultipartFile(str(path))
    async with aiosonic.HTTPClient() as client:
        with pytest.raises(ConnectionDisconnected):
            await client.post(http_serv + "/post", data={"file": part}, multipart=True)
        assert opened[0].closed
        async with aclosing(source()) as body:
            with pytest.raises(ConnectionDisconnected):
                await client.post(http_serv + "/post", data=body)
            assert await anext(body) == b"remaining"


def _expected_body(*parts: Tuple[str, str, str]) -> str:
    body = "".join(
        f'--boundary-{"b" * 32}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"'
        f"\r\n\r\n{content}\r\n"
        for name, filename, content in parts
    )
    return f"{body}--boundary-{'b' * 32}--"


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("server, path", [("http_serv", "/redirect?code=307"), ("http2_serv", "/redirect")])
async def test_followed_redirect_sends_the_multipart_dict_again(
    server: str, path: str, request: pytest.FixtureRequest, mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("aiosonic.client.token_hex", return_value="b" * 32)
    (tmp_path / "own.txt").write_bytes(b"from a path")
    (tmp_path / "supplied.txt").write_bytes(b"skipped,from the caller")
    url = request.getfixturevalue(server)
    with open(tmp_path / "supplied.txt", "rb") as supplied:
        data = {"a": supplied, "b": MultipartFile(str(tmp_path / "own.txt"))}
        async with aiosonic.HTTPClient(verify_ssl=False, http2=server == "http2_serv") as client:
            response = await client.post(url + path, data=data, multipart=True, follow=True)
            assert [hop.status_code for hop in response.history] in ([307], [308])
            assert await response.text() == _expected_body(
                ("a", "supplied.txt", "skipped,from the caller"), ("b", "own.txt", "from a path")
            )
        assert supplied.closed


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_interrupted_resend_closes_the_multipart_file_object(
    http_serv: str, mocker: MockerFixture, tmp_path: Path
) -> None:
    path = tmp_path / "input.txt"
    path.write_bytes(b"payload")
    write = Connection.write
    sends: List[bytes] = []

    def lose_the_resend(connection: Connection, data: bytes) -> None:
        if b"payload" in data:
            sends.append(data)
            if len(sends) == 2:
                raise ConnectionDisconnected()
        write(connection, data)

    mocker.patch.object(Connection, "write", lose_the_resend)
    with open(path, "rb") as supplied:
        async with aiosonic.HTTPClient() as client:
            with pytest.raises(ConnectionDisconnected):
                await client.post(http_serv + "/redirect?code=307", data={"a": supplied}, multipart=True, follow=True)
        assert len(sends) == 2
        assert supplied.closed


class _OneShotFile(BytesIO):
    name = "tests/files/bar.txt"

    def tell(self) -> int:
        raise UnsupportedOperation("tell")

    def seek(self, *args: int) -> int:
        raise UnsupportedOperation("seek")


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("body", ["iterator", "one_shot_file"])
async def test_followed_redirect_refuses_a_body_it_can_not_send_again(http_serv: str, body: str) -> None:
    async def source() -> AsyncIterator[bytes]:
        yield b"payload"

    supplied = _OneShotFile(Path(_OneShotFile.name).read_bytes())
    kwargs = {"data": source()} if body == "iterator" else {"data": {"a": supplied}, "multipart": True}
    async with aiosonic.HTTPClient() as client:
        with pytest.raises(StreamConsumed, match="can not be sent again"):
            await client.post(http_serv + "/redirect?code=307", follow=True, **kwargs)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_path_multipart_file_is_sent_again(http_serv: str, mocker: MockerFixture, tmp_path: Path) -> None:
    mocker.patch("aiosonic.client.token_hex", return_value="b" * 32)
    path = tmp_path / "input.txt"
    part = MultipartFile(str(path))
    data = {"a": part, "b": part}
    async with aiosonic.HTTPClient() as client:

        async def post() -> str:
            response = await client.post(http_serv + "/post", data=data, multipart=True)
            return await response.text()

        for content in ("first", "a longer second"):
            path.write_text(content)
            expected = _expected_body(("a", "input.txt", content), ("b", "input.txt", content))
            assert await post() == expected
            assert await asyncio.gather(post(), post()) == [expected, expected]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("from_path", [True, False])
async def test_multipart_file_changed_after_a_failed_connection(
    http_serv: str, from_path: bool, mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("aiosonic.client.token_hex", return_value="b" * 32)
    path = tmp_path / "input.txt"
    path.write_bytes(b"first")
    supplied = BytesIO(b"first")
    part = MultipartFile(str(path) if from_path else supplied, filename="input.txt")
    async with aiosonic.HTTPClient() as client:
        refused = mocker.patch.object(Connection, "connect", side_effect=OSError("refused"))
        with pytest.raises(OSError, match="refused"):
            await client.post(http_serv + "/post", data={"a": part}, multipart=True)
        mocker.stop(refused)
        path.write_bytes(b"a longer second")
        supplied.write(b"a longer second")
        supplied.seek(0)
        response = await client.post(http_serv + "/post", data={"a": part}, multipart=True)
        assert await response.text() == _expected_body(("a", "input.txt", "a longer second"))


@pytest.mark.asyncio
async def test_post_multipart(http_serv):
    """Test post multipart."""
    url = f"{http_serv}/upload_file"
    data = {"foo": open("tests/files/bar.txt", "rb"), "field1": "foo"}

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=data, multipart=True)
        assert res.status_code == 200
        # assert await res.content() == b"bar\n-foo"
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_post_multipart_with_class(http_serv):
    """Test post multipart."""
    url = f"{http_serv}/upload_file"

    form = MultipartForm()
    form.add_field("foo", open("tests/files/bar.txt", "rb"), "myfile.txt")
    form.add_field("field1", "foo")

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=form)
        assert res.status_code == 200
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_post_multipart_with_metadata(http_serv):
    """Test post multipart with custom filename and content-type."""
    from aiosonic.client import MultipartFile

    url = f"{http_serv}/upload_file"
    file_obj = open("tests/files/bar.txt", "rb")
    data = {
        "foo": MultipartFile(file_obj, filename="custom_name.txt", content_type="text/plain"),
        "field1": "foo",
    }

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=data, multipart=True)
        assert res.status_code == 200
        # Assume server checks for custom filename and content-type
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_multipart_size_precalculation():
    """Test that multipart body size is precalculated without building body."""
    # Mock data with file
    file_obj = BytesIO(b"ABC")
    data = {
        "field1": "value1",
        "file": MultipartFile(file_obj, filename="test.txt", content_type="text/plain"),
    }
    boundary = "test-boundary"
    headers = {}

    # This should precalculate size and set Content-Length header
    body_iter = await _send_multipart(data, boundary, headers)
    assert hasattr(body_iter, "__aiter__")

    # Collect streamed chunks into bytes to validate size
    collected = b""
    async for chunk in body_iter:
        collected += chunk

    assert len(collected) > 0
    assert collected.endswith(b"ABC\r\n--test-boundary--")
    assert "Content-Length" in headers
    assert headers["Content-Length"] == str(len(collected))


@pytest.mark.asyncio
async def test_multipart_backward_compatibility(http_serv):
    """Test that old multipart dict format still works."""
    url = f"{http_serv}/upload_file"
    data = {"foo": open("tests/files/bar.txt", "rb"), "field1": "foo"}

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=data, multipart=True)
        assert res.status_code == 200
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_legacy_multipart_uses_cryptographic_boundary(http_serv, mocker):
    """Test legacy multipart uses a cryptographically secure boundary."""
    token_hex = mocker.patch("aiosonic.client.token_hex", return_value="b" * 32)
    url = f"{http_serv}/upload_file"
    data = {"foo": open("tests/files/bar.txt", "rb"), "field1": "foo"}

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=data, multipart=True)
        assert res.status_code == 200
        assert await res.text() == "bar-foo"

    token_hex.assert_called_once_with(16)


@pytest.mark.asyncio
async def test_post_multipart_with_multipartfile_class(http_serv):
    """Test post multipart using MultipartForm with MultipartFile instance."""
    from aiosonic.multipart import MultipartFile

    url = f"{http_serv}/upload_file"

    form = MultipartForm()
    file_obj = open("tests/files/bar.txt", "rb")
    multipart_file = MultipartFile(file_obj, filename="custom_bar.txt", content_type="text/plain")
    form.add_field("foo", multipart_file)
    form.add_field("field1", "foo")

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=form)
        assert res.status_code == 200
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_post_multipart_with_multipartfile_path(http_serv):
    """Test post multipart using MultipartForm with MultipartFile from file path."""
    from aiosonic.multipart import MultipartFile

    url = f"{http_serv}/upload_file"

    form = MultipartForm()
    multipart_file = MultipartFile("tests/files/bar.txt", filename="custom_bar.txt", content_type="text/plain")
    form.add_field("foo", multipart_file)
    form.add_field("field1", "foo")

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=form)
        assert res.status_code == 200
        assert await res.text() == "bar-foo"


@pytest.mark.asyncio
async def test_multipartfile_lazy_file_opening():
    """Test that MultipartFile with file path doesn't open file until accessed."""
    # Test with file path - file should not be opened until file_obj is accessed
    multipart_file = MultipartFile("tests/files/bar.txt")
    assert multipart_file._file_obj is None  # File not opened yet

    # Access file_obj - should open the file
    with multipart_file.file_obj:
        assert multipart_file._file_obj is not None
        assert not multipart_file._file_obj.closed

    # After context, file should be closed
    assert multipart_file._file_obj.closed

    # Test with file object - should use the provided object
    file_obj = open("tests/files/bar.txt", "rb")
    multipart_file2 = MultipartFile(file_obj)
    assert multipart_file2._file_obj is file_obj  # Uses provided object
    file_obj.close()


@pytest.mark.asyncio
async def test_multipartfile_default_filename_is_basename():
    """Test that MultipartFile sends the basename of a file object's name, not the path it was opened by."""
    with open("tests/files/bar.txt", "rb") as file_obj:
        assert MultipartFile(file_obj).filename == "bar.txt"
    assert MultipartFile(BytesIO(b"ABC")).filename == "file"

    form = MultipartForm()
    form.add_field("foo", MultipartFile(open("tests/files/bar.txt", "rb")))
    body, _ = await form.get_body_size()
    assert b'name="foo"; filename="bar.txt"\r\n' in body

    headers = {}
    data = {"foo": MultipartFile(open("tests/files/bar.txt", "rb"))}
    body = b"".join([chunk async for chunk in await _send_multipart(data, "test-boundary", headers)])
    assert b'name="foo"; filename="bar.txt"\r\n' in body
    assert headers["Content-Length"] == str(len(body))


@pytest.mark.asyncio
async def test_multipartform_doesnt_open_files_during_construction():
    """Test that MultipartForm doesn't open files during construction, only during sending."""
    # Create MultipartFile with file path
    multipart_file = MultipartFile("tests/files/bar.txt")
    assert multipart_file._file_obj is None  # File not opened yet

    # Create form and add the file
    form = MultipartForm()
    form.add_field("file", multipart_file)

    # File should still not be opened after adding to form
    assert multipart_file._file_obj is None

    # File should be opened when we access file_obj during sending
    # Let's simulate what happens during _generate_chunks
    file_obj = multipart_file.file_obj  # This should open the file
    assert multipart_file._file_obj is not None
    assert not file_obj.closed

    # Clean up
    file_obj.close()


@pytest.mark.asyncio
async def test_request_multipart_value_error():
    """Connection error check."""
    async with aiosonic.HTTPClient() as client:
        with pytest.raises(ValueError):
            await client.post("foo", data=b"foo", multipart=True)
