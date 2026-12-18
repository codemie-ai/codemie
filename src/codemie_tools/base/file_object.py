# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import base64
import logging
import re
from typing import Any, Optional

import chardet
from pydantic import BaseModel

from codemie_tools.base.string_serializer import StringSerializer

logger = logging.getLogger(__name__)

UTF_8 = "utf-8"

# The detector never reads more than this many bytes, taken as _DETECT_SAMPLES slices spread over the file.
_DETECT_WINDOW = 1 << 20
_DETECT_SAMPLES = 8
_SAMPLE_SIZE = _DETECT_WINDOW // _DETECT_SAMPLES
_NON_ASCII = re.compile(rb"[\x80-\xff]")
# ISO-2022 text is 7-bit ASCII on the wire: only its ESC $ designation marks the multibyte set.
_ISO_2022_MARKER = b"\x1b$"
_ISO_2022_PREFIX = "ISO-2022"
# Head sample (in bytes) for the alternating-NUL check of BOM-less UTF-16.
_NUL_SAMPLE = 8192
_UTF16_UNIT = 2  # bytes per UTF-16 code unit

# (BOM, codec, bytes to skip before decoding). The utf-8-sig codec removes its own BOM.
# UTF-32 BOMs come first: the UTF-32 LE BOM starts with the UTF-16 LE BOM.
_BOM_CODECS = (
    (b"\xff\xfe\x00\x00", "utf-32-le", 4),
    (b"\x00\x00\xfe\xff", "utf-32-be", 4),
    (b"\xef\xbb\xbf", "utf-8-sig", 0),
    (b"\xff\xfe", "utf-16-le", 2),
    (b"\xfe\xff", "utf-16-be", 2),
)


def _decode_bom_marked(data: bytes | bytearray) -> str | None:
    """Decode data that starts with a BOM, without the BOM. Return None if no BOM or decode fails."""
    for bom, codec, skip in _BOM_CODECS:
        if data.startswith(bom):
            try:
                return data[skip:].decode(codec)
            except UnicodeDecodeError:
                return None
    return None


def _decode_nul_parity(data: bytes | bytearray) -> str | None:
    """Decode BOM-less UTF-16 when NUL bytes of the head sample sit on one byte parity only."""
    sample_len = min(len(data), _NUL_SAMPLE) // _UTF16_UNIT * _UTF16_UNIT
    if sample_len < _UTF16_UNIT:
        return None
    sample = data[:sample_len]
    even_nuls = sample[0::2].count(0)
    odd_nuls = sample[1::2].count(0)
    threshold = max(2, sample_len // 40)
    if odd_nuls >= threshold and even_nuls <= odd_nuls // 10:
        codec = "utf-16-le"
    elif even_nuls >= threshold and odd_nuls <= even_nuls // 10:
        codec = "utf-16-be"
    else:
        return None
    try:
        return data.decode(codec)
    except UnicodeDecodeError:
        return None


def _detection_sample(data: bytes | bytearray, start: int) -> bytes:
    """Up to _DETECT_WINDOW bytes of data[start:], as slices that each begin at a non-ASCII byte, spread evenly."""
    if len(data) - start <= _DETECT_WINDOW:
        return bytes(data[start:])
    step = (len(data) - start) // _DETECT_SAMPLES
    parts = []
    end = start
    for index in range(_DETECT_SAMPLES):
        found = _NON_ASCII.search(data, max(start + index * step, end))
        if found is None:
            break
        end = found.start() + _SAMPLE_SIZE
        parts.append(bytes(data[found.start() : end]))
    return b"".join(parts)


def _decode_detected(data: bytes | bytearray, encoding: str, confidence: float | None) -> str | None:
    """Decode with the detected codec; bytes it cannot map become U+FFFD. None if the codec is unknown."""
    try:
        return data.decode(encoding)
    except UnicodeDecodeError:
        logger.warning(
            "Text decoded with replacement characters: encoding=%s confidence=%s bytes=%d",
            encoding,
            confidence,
            len(data),
        )
        return data.decode(encoding, errors="replace")
    except LookupError:
        return None


def _decode_iso_2022(data: bytes | bytearray) -> str | None:
    """Decode ISO-2022 text (JP, KR, CN). Its bytes are valid UTF-8, so UTF-8 would accept the escapes."""
    marker = data.find(_ISO_2022_MARKER)
    if marker < 0:
        return None
    try:
        data.decode("ascii")
    except UnicodeDecodeError:
        return None  # Not 7-bit: not ISO-2022, and the main detector call keeps the one 1 MiB budget.
    info = chardet.detect(bytes(data[marker : marker + _DETECT_WINDOW]))
    encoding = info.get("encoding") if info else None
    if not encoding or not encoding.upper().startswith(_ISO_2022_PREFIX):
        return None
    return _decode_detected(data, encoding, info.get("confidence"))


def decode_text_bytes(data: bytes | bytearray) -> str:
    """
    Decode text bytes of unknown encoding. Never raises.

    Steps, in order: BOM, alternating-NUL signal (BOM-less UTF-16), ISO-2022 escapes, strict UTF-8, then the
    detector on at most 1 MiB sampled from the first non-ASCII byte onwards, and last UTF-8 with replacement
    characters. A byte the detected codec cannot map is replaced and logged, not a reason to drop the codec.
    """
    text = _decode_bom_marked(data)
    if text is not None:
        return text
    text = _decode_nul_parity(data)
    if text is not None:
        return text
    text = _decode_iso_2022(data)
    if text is not None:
        return text
    try:
        return data.decode(UTF_8)
    except UnicodeDecodeError:
        pass
    try:
        data.decode("ascii")
        start = 0
    except UnicodeDecodeError as error:
        start = error.start
    encoding_info = chardet.detect(_detection_sample(data, start))
    encoding = encoding_info.get("encoding") if encoding_info else None
    if encoding:
        text = _decode_detected(data, encoding, encoding_info.get("confidence"))
        if text is not None:
            return text
    logger.warning(
        "Text decoded as UTF-8 with replacement characters: detected=%s confidence=%s bytes=%d",
        encoding,
        (encoding_info or {}).get("confidence"),
        len(data),
    )
    return data.decode(UTF_8, errors="replace")


def normalise_mime(mime: str) -> str:
    """Lowercase and strip MIME parameters: 'Image/SVG+XML; charset=utf-8' → 'image/svg+xml'."""
    return mime.split(";")[0].strip().lower()


class MimeType:
    """A class to represent the MIME type of a file"""

    IMG_PREFIX = 'image'

    CSV_TYPE = 'text/csv'
    PNG_TYPE = 'image/png'
    PDF_TYPE = 'application/pdf'
    SVG_TYPE = 'image/svg+xml'
    PPTX_TYPE = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
    XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    XLS_TYPE = 'application/vnd.ms-excel'
    XLSB_TYPE = 'application/vnd.ms-excel.sheet.binary.macroenabled.12'
    DOCX_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'

    ACTIVE_CONTENT_TYPES: frozenset = frozenset(
        {
            "text/html",
            "image/svg+xml",
            "text/xml",
            "application/xml",
            "application/xhtml+xml",
            "application/rss+xml",
            "application/atom+xml",
        }
    )

    def __init__(self, mime_type: str):
        self.mime_type = mime_type

    @property
    def is_active_content(self) -> bool:
        """True for MIME types that execute script when rendered as a top-level document."""
        return normalise_mime(self.mime_type) in self.ACTIVE_CONTENT_TYPES

    @property
    def is_image(self) -> bool:
        """Check if the mime type is an image, excluding SVG"""
        return self.mime_type.startswith(self.IMG_PREFIX) and self.mime_type != self.SVG_TYPE

    @property
    def is_csv(self) -> bool:
        """Check if the mime type is a CSV file"""
        return self.mime_type == self.CSV_TYPE

    @property
    def is_png(self) -> bool:
        """Check if the mime type is a PNG image"""
        return self.mime_type == self.PNG_TYPE

    @property
    def is_pdf(self) -> bool:
        """Check if the mime type is a PDF file"""
        return self.mime_type == self.PDF_TYPE

    @property
    def is_pptx(self) -> bool:
        """Check if the mime type is a PPTX (PowerPoint) file"""
        return self.mime_type == self.PPTX_TYPE

    @property
    def is_excel(self) -> bool:
        """Check if the mime type is an Excel file (XLS, XLSX, or XLSB)"""
        return normalise_mime(self.mime_type) in [self.XLSX_TYPE, self.XLS_TYPE, self.XLSB_TYPE]

    @property
    def is_docx(self) -> bool:
        """Check if the mime type is a DOCX (Word) file"""
        return self.mime_type == self.DOCX_TYPE

    @property
    def is_text_based(self) -> bool:
        """Check if the mime type is text-based"""
        return self.mime_type is not None and self.mime_type.startswith('text')


class FileObject(BaseModel):
    """
    A representation of a file object.

    Attributes:
        name (str): The name of the file.
        mime_type (str): The type of the file.
        path (str): The path where the file is located.
        owner (str): The owner of the file.
        content (Any, optional): The content of the file. Defaults to None.
    """

    name: str
    mime_type: str
    owner: str
    path: Optional[str] = None
    content: Optional[Any] = None

    @staticmethod
    def to_string_content(file_content: str | bytes):
        """
        Converts file content to string representation.

        Parameters:
            file_content (str|bytes): The content to be converted to string.

        Returns:
            str: The content as a string, with encoding detection for bytes input.
        """
        if isinstance(file_content, str):
            return file_content
        return decode_text_bytes(file_content)

    def to_encoded_url(self) -> str:
        """
        Generates a base64 encoded URL consisting of the mime_type, owner, and file name.

        Returns:
            str: The base64 encoded URL.
        """
        return StringSerializer.serialize([self.mime_type, self.owner, self.name])

    @staticmethod
    def from_encoded_url(encoded_url: str):
        """
        Creates a FileObject from a base64 encoded URL.

        Parameters:
            encoded_url (str): The base64 encoded URL containing mime_type, owner, and file name.

        Returns:
            FileObject: An instance of FileObject.
        """
        deserialized_data = StringSerializer.deserialize(encoded_url)
        if len(deserialized_data) != 3:
            raise ValueError(
                f"Invalid encoded URL data: {encoded_url}, "
                f"expected 3 values but got {len(deserialized_data)}: {deserialized_data}"
            )

        mime_type, owner, name = deserialized_data
        return FileObject(name=name, mime_type=mime_type, owner=owner)

    def is_image(self) -> bool:
        """
        Checks if the file is an image.

        Returns:
            bool: True if the file is an image, False otherwise.
        """
        return MimeType(self.mime_type).is_image

    def is_text_based(self) -> bool:
        """
        Checks if the file has a text-based MIME type.

        Returns:
            bool: True if the file is text-based, False otherwise.
        """
        return MimeType(self.mime_type).is_text_based

    def base64_content(self) -> str:
        """
        Encodes the content of the file to base64.

        Returns:
            str: The base64 encoded content.
        """
        prefix = "data:" + self.mime_type + ";base64,"
        return prefix + self.to_image_base64()

    def to_image_base64(self):
        """
        Encodes the file content to base64 for image representation.

        Returns:
            str: The base64 encoded content as a string.
        """
        return base64.b64encode(self.content).decode(UTF_8)

    def bytes_content(self) -> Optional[bytes]:
        """
        Returns the content of the file as bytes.

        If the content is already in bytes format, returns it directly.
        Otherwise, encodes the string content to bytes using UTF-8 encoding.
        If content is None, returns None.

        Returns:
            Optional[bytes]: The file content as bytes, or None if content is None.
        """
        if self.content is None:
            return None

        if isinstance(self.content, bytes):
            return self.content

        return self.content.encode(UTF_8, errors='replace')

    def string_content(self) -> Optional[str]:
        """
        Returns the content of the file as a string.

        Uses the to_string_content static method to convert the file content to a string.
        If content is None, returns None.

        Returns:
            Optional[str]: The file content as a string, or None if content is None.
        """
        if self.content is None:
            return None

        return self.to_string_content(self.content)

    def __str__(self) -> str:
        return self.__repr__()

    def __repr__(self) -> str:
        return f"<File: name={self.name}, mime_type = {self.mime_type}, owner={self.owner}, path={self.path}>"
