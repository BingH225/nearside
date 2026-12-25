import struct
import zlib
from collections.abc import Iterator

SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_CHUNKS = {b"tEXt", b"zTXt", b"iTXt"}
CARD_KEYS = {b"chara", b"ccv3"}


def chunks(png: bytes) -> Iterator[tuple[bytes, bytes]]:
    if not png.startswith(SIGNATURE):
        raise ValueError("角色卡图片必须是 PNG")
    offset = len(SIGNATURE)
    while offset + 12 <= len(png):
        size, kind = struct.unpack_from(">I4s", png, offset)
        end = offset + 12 + size
        if end > len(png):
            break
        yield kind, png[offset + 8 : end - 4]
        if kind == b"IEND":
            return
        offset = end
    raise ValueError("PNG 数据不完整")


def text_value(kind: bytes, data: bytes) -> bytes:
    _, separator, value = data.partition(b"\0")
    if not separator:
        raise ValueError("PNG 文本块缺少分隔符")
    if kind == b"tEXt":
        return value
    if kind == b"zTXt" and value.startswith(b"\0"):
        return zlib.decompress(value[1:])
    if kind == b"iTXt" and value[:2] in (b"\0\0", b"\x01\0"):
        _, _, content = value[2:].split(b"\0", 2)
        return zlib.decompress(content) if value[0] else content
    raise ValueError("PNG 角色卡文本块格式不支持")


def make_chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind + data)
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def blank_png() -> bytes:
    header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    return b"".join((
        SIGNATURE,
        make_chunk(b"IHDR", header),
        make_chunk(b"IDAT", zlib.compress(b"\0" * 5)),
        make_chunk(b"IEND", b""),
    ))
