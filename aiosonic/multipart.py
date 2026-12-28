from __future__ import annotations
import asyncio
import logging
import os
from collections import Counter
from contextlib import aclosing
from functools import partial
from io import IOBase
from os.path import basename
from secrets import token_hex
from typing import AsyncGenerator, Dict, Optional, Union, cast
from weakref import ReferenceType, ref

from aiosonic.exceptions import StreamConsumed
from aiosonic.resolver import get_loop

_CHUNK_SIZE = 1024 * 1024  # 1mb


class MultipartFile:
    """A class to represent a file in multipart data with metadata.

    This class encapsulates a file path or file object along with its filename and content type,
    providing convenient access to file properties such as size.

    Args:
        file_path_or_obj (Union[str, IOBase]): Path to file or opened file object for multipart data.
        filename (Optional[str]): The name of the file. If not provided, defaults to
            the basename of the file path or file object's name.
        content_type (Optional[str]): The MIME type of the file. If not provided,
            it may be inferred or left unspecified.
    """

    def __init__(
        self,
        file_path_or_obj: Union[str, IOBase],
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ):
        if isinstance(file_path_or_obj, str):
            self.file_path: Optional[str] = file_path_or_obj
            self._file_obj: Optional[IOBase] = None
            self.filename = filename or basename(file_path_or_obj)
        else:
            self.file_path = None
            self._file_obj = file_path_or_obj
            self.filename = filename or basename(str(getattr(file_path_or_obj, "name", "file")))
        self.content_type = content_type
        self._size: Optional[int] = None

    @property
    def file_obj(self) -> IOBase:
        """Return the file object, opening it if necessary."""
        if self._file_obj is None and self.file_path is not None:
            self._file_obj = open(self.file_path, "rb")
        return cast(IOBase, self._file_obj)

    def _take_file_obj(self) -> IOBase:
        """Give the file object to read. A path-backed one is handed over, so that each send has its own."""
        if self.file_path is None:
            return self.file_obj
        file_obj, self._file_obj = self._file_obj, None
        if file_obj is None or file_obj.closed:
            file_obj = open(self.file_path, "rb")
        return file_obj

    @property
    def size(self) -> int:
        """Calculate the file size, which is cached only for a file object."""
        if self._size is None or self.file_path is not None:
            if self.file_path is not None:
                # We have a file path, use os.path.getsize for efficiency
                try:
                    self._size = os.path.getsize(self.file_path)
                except OSError:
                    self._size = 0
            else:
                # We have a file object, use seek/tell
                try:
                    current_pos = self.file_obj.tell()
                    self.file_obj.seek(0, 2)
                    self._size = self.file_obj.tell()
                    self.file_obj.seek(current_pos)
                except (OSError, AttributeError):
                    self._size = 0
        return self._size

    def _size_to_send(self) -> int:
        """Measure the file again while it can be, as it may have changed since it was last sent."""
        if not getattr(self._file_obj, "closed", True):
            self._size = None
        return self.size


def _close_interrupted(file_obj: IOBase, pending: Optional[asyncio.Future[bytes]] = None) -> None:
    """Observe a late read failure without masking the error that stopped the upload."""
    if pending is not None and not pending.cancelled():
        pending.exception()
    try:
        file_obj.close()
    except Exception:
        logging.getLogger("aiosonic").warning("Could not close multipart file", exc_info=True)


class _HeldFile:
    """A caller's file object of a multipart dict, kept open while a redirect may send it again."""

    __slots__ = ("file_obj", "start", "sent")

    def __init__(self, file_obj: IOBase):
        self.file_obj = file_obj
        self.sent = False
        try:
            self.start: Optional[int] = file_obj.tell()
            file_obj.seek(self.start)
        except (AttributeError, OSError, ValueError):
            self.start = None

    def rewind(self):
        """Go back to where the first send started.

        Raises:
            StreamConsumed: If the file object is not seekable.
        """
        if self.start is None:
            raise StreamConsumed("a file object of the multipart body is not seekable, it can not be sent again")
        self.file_obj.seek(self.start)

    def release(self):
        """Close the file object if it was read to the end."""
        if self.sent:
            _close_interrupted(self.file_obj)


def _hold_files(data: Dict[str, Union[str, IOBase, MultipartFile]]) -> Dict[int, _HeldFile]:
    """Hold the caller's file objects of a multipart dict.

    One used in several fields is left out, as it is closed after the first one.
    """
    files = []
    for value in data.values():
        if isinstance(value, IOBase):
            files.append(value)
        elif isinstance(value, MultipartFile) and value.file_path is None:
            files.append(value.file_obj)
    uses = Counter(map(id, files))
    return {id(file_obj): _HeldFile(file_obj) for file_obj in files if uses[id(file_obj)] == 1}


async def _file_chunks(
    part: Union[IOBase, MultipartFile],
    chunk_size: int,
    *,
    owned: bool = False,
    header: Optional[str] = None,
    held: Optional[Dict[int, _HeldFile]] = None,
) -> AsyncGenerator[bytes, None]:
    """Release files opened by aiosonic even if the consumer stops during a worker read."""
    if isinstance(part, MultipartFile):
        owned = owned or part.file_path is not None
        file_obj = part._take_file_obj()
    else:
        file_obj = part
    kept = held.get(id(file_obj)) if held else None
    resend = kept is not None and kept.sent
    owned = owned or resend

    pending: Optional[asyncio.Future[bytes]] = None
    try:
        if header is not None:
            yield header.encode()
        loop = get_loop()
        while True:
            pending = loop.run_in_executor(None, file_obj.read, chunk_size)
            if owned:
                await asyncio.wait([pending])
            data = await pending
            if not data:
                break
            yield data
    except BaseException:
        if owned:
            if resend:
                kept.sent = False
            if pending is not None and not pending.done():
                pending.add_done_callback(partial(_close_interrupted, file_obj))
            else:
                _close_interrupted(file_obj, pending)
        raise
    else:
        if kept:
            kept.sent = True
        else:
            file_obj.close()


class MultipartForm:
    """
    A class to handle multipart form data for HTTP requests.

    Example:

    .. code-block:: python

        import asyncio
        import aiosonic
        from aiosonic.multipart import MultipartForm, MultipartFile

        async def upload_file():
            client = aiosonic.HTTPClient()
            form = MultipartForm()

            # Add a text field
            form.add_field("field1", "value1")

            # Add a file to upload using file path
            form.add_file("file1", "path/to/your/file.txt")

            # Add a file using MultipartFile for more control (with file path)
            multipart_file = MultipartFile("img.png", filename="custom.png", content_type="image/png")
            form.add_field("image", multipart_file)

            # Or with an already opened file object (caller responsible for closing)
            file_obj = open("path/to/your/document.pdf", "rb")
            multipart_file2 = MultipartFile(file_obj, filename="doc.pdf", content_type="application/pdf")
            form.add_field("document", multipart_file2)
            # Close the file after the request if needed
            # file_obj.close()

            # Make the POST request with MultipartForm directly
            url = "https://your-upload-endpoint.com/upload"
            response = await client.post(url, data=form)

            print("Response Status:", response.status_code)
            response_data = await response.text()
            print("Response Body:", response_data)

        if __name__ == '__main__':
            asyncio.run(upload_file())
    """

    def __init__(self):
        """Initializes an empty list for fields and generates a boundary."""
        self.fields = []
        self._opened_files: Dict[int, ReferenceType[IOBase]] = {}
        self.boundary = f"boundary-{token_hex(16)}"

    def add_field(
        self,
        name: str,
        value: Union[str, IOBase, MultipartFile],
        filename: Optional[str] = None,
    ):
        """Adds a field to the multipart form data.

        Args:
            name (str): The name of the field.
            value (Union[str, IOBase, MultipartFile]): Field value: str, IOBase, or MultipartFile.
            filename (Optional[str]): File name if value is file-like or MultipartFile.
                                      Defaults to the file's name if not provided.
        """
        if isinstance(value, MultipartFile):
            if not filename:
                filename = value.filename
            self.fields.append((name, value, filename))
        elif isinstance(value, IOBase):
            if not filename:
                filename = os.path.basename(getattr(value, "name", "file"))  # Default to the file's name
            self.fields.append((name, value, filename))
        else:
            self.fields.append((name, value))

    def add_file(self, name: str, file_path: str, filename: Optional[str] = None):
        """Adds a file to the multipart form data.

        The file opens immediately. Once body iteration starts, completing
        or closing the body also closes files opened by this method.

        Args:
            name (str): The name of the file field.
            file_path (str): The file path of the file to be added.
            filename (Optional[str]): File name for server. Defaults to file's name.
        """
        file = open(file_path, "rb")
        self.add_field(name, file, filename or os.path.basename(file_path))
        self._opened_files[id(file)] = ref(file)

    def _take_file(self, value: object) -> bool:
        """Transfer cleanup of an add_file handle without retaining removed fields."""
        opened = self._opened_files.pop(id(value), None)
        return opened is not None and opened() is value

    async def _generate_chunks(self) -> AsyncGenerator[bytes, None]:
        """Yields chunks of the multipart buffer containing all fields asynchronously."""
        for field in self.fields:
            yield (f"--{self.boundary}\r\n").encode()
            if isinstance(field[1], (IOBase, MultipartFile)):
                to_write = "Content-Disposition: form-data; " + f'name="{field[0]}"; filename="{field[2]}"\r\n\r\n'
                yield to_write.encode()

                owned = self._take_file(field[1])
                async with aclosing(_file_chunks(field[1], _CHUNK_SIZE, owned=owned)) as chunks:
                    async for data in chunks:
                        yield data
                yield b"\r\n"
            else:
                yield (f'Content-Disposition: form-data; name="{field[0]}"\r\n\r\n').encode()
                yield field[1].encode() + b"\r\n"

        yield (f"--{self.boundary}--").encode()

    async def get_buffer(self) -> AsyncGenerator[bytes, None]:
        """Returns an asynchronous iterator that generates the constructed multipart buffer."""
        try:
            async with aclosing(self._generate_chunks()) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            if self._opened_files:
                for field in self.fields:
                    if self._take_file(field[1]):
                        _close_interrupted(field[1])
                self._opened_files.clear()

    async def get_body_size(self):
        """Calculate total multipart body size and return with body.

        This function asynchronously constructs the body by iterating over the chunks
        generated by the get_buffer method. It accumulates the total size of the body
        in bytes while building the complete body as a byte string.

        Returns:
            tuple: (multipart body bytes, size).
        """
        body = b""
        size = 0
        async for chunk in self.get_buffer():
            body += chunk
            size += len(chunk)
        return body, size

    def get_headers(self, size=None):
        """Returns the headers for the multipart form data."""
        headers = {"Content-Type": f"multipart/form-data; boundary={self.boundary}"}
        if size:
            headers["Content-Length"] = str(size)
        return headers
