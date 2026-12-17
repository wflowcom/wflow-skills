"""Open one wflow-mcp download archive with nothing but the Python standard library.

This is the script `get_download_archive_format` hands out, and it is a real module here rather
than a text blob so that ruff and mypy check what strangers are told to run, and so the tool can
return its own source instead of a copy that drifts.

`7z x -p'<password>' file.zip` does the same job in a fraction of the time. This exists for the
host that has no archiver and cannot install one, which is the only reason to accept the cost
below.

The archive is WinZip AE-2: AES-256 in CTR mode, PBKDF2-HMAC-SHA1 at 1000 iterations, HMAC-SHA1
authenticity over the ciphertext, one entry, CRC32 deliberately zeroed. Every primitive the
standard library has is taken from it — `hashlib.pbkdf2_hmac`, `hmac`, `zlib` — and AES, which it
does not have, is the fifty lines below.

Only the forward cipher is here. CTR encrypts a counter and XORs the result, so decryption never
runs AES backwards: there is no inverse S-box and no inverse MixColumns, and half of a textbook
implementation is therefore absent by design rather than by omission.

The cost is speed, and it is the reason the description leads with `7z`: the block cipher is pure
Python, so throughput is a few hundred kilobytes a second rather than gigabytes. A T-table form
would be roughly four times faster for about the same line count; it is not here because the fast
path is an archiver, and someone checking this against the AES specification should not have to
unpick table lookups to do it.

The S-box and the two GF(2**8) multiplication tables are generated from their definitions rather
than transcribed. A mistyped byte in a 256-entry table yields plaintext that is wrong with no
indication of where, and the generator is eleven lines that a test can pin.
"""

import hashlib
import hmac
import struct
import sys
import zlib
from pathlib import Path, PurePosixPath

_CHUNK = 1 << 16
_LOCAL_SIGNATURE = 0x04034B50
_EXTRA_AES = 0x9901
_METHOD_STORED, _METHOD_DEFLATE, _METHOD_AES = 0, 8, 99
_AES_256, _SALT_BYTES, _KEY_BYTES, _ITERATIONS, _AUTH_BYTES, _VERIFIER_BYTES = 3, 16, 32, 1000, 10, 2


def _xtime(value: int) -> int:
    """Multiply by x in GF(2**8), reducing by the AES polynomial x**8 + x**4 + x**3 + x + 1."""
    doubled = value << 1
    return (doubled ^ 0x1B) & 0xFF if doubled & 0x100 else doubled


def _tables() -> tuple[bytes, bytes, bytes]:
    """The S-box and the times-two and times-three tables, all derived from their definitions.

    The S-box is the multiplicative inverse in GF(2**8) followed by AES's affine transform. The
    inverse comes from exponential and logarithm tables over the generator 3, which is the shortest
    correct way to get it; `rotated` holds the byte twice so a rotate-left by n is a shift right by
    8 - n, which keeps the affine transform on one expression.
    """
    exponent, logarithm, value = [0] * 256, [0] * 256, 1
    for power in range(255):
        exponent[power] = value
        logarithm[value] = power
        value ^= _xtime(value)
    sbox = bytearray(256)
    for byte in range(256):
        inverse = 0 if byte == 0 else exponent[(255 - logarithm[byte]) % 255]
        rotated = inverse << 8 | inverse
        sbox[byte] = (
            inverse
            ^ (rotated >> 7 & 0xFF)
            ^ (rotated >> 6 & 0xFF)
            ^ (rotated >> 5 & 0xFF)
            ^ (rotated >> 4 & 0xFF)
            ^ 0x63
        )
    return bytes(sbox), bytes(_xtime(byte) for byte in range(256)), bytes(_xtime(byte) ^ byte for byte in range(256))


_SBOX, _MUL2, _MUL3 = _tables()


def _schedule(key: bytes) -> list[list[int]]:
    """AES key expansion: one four-byte word per state column per round, 60 of them for AES-256.

    Written for any legal key length rather than for 32 bytes only, because the two branches that
    differ — the RotWord/SubWord/Rcon step and the extra SubWord that only keys longer than six
    words take — are two lines, and a version hard-coded to AES-256 would hide which line is which.
    """
    words = len(key) // 4
    total = 4 * (words + 6 + 1)
    expanded = [list(key[4 * index : 4 * index + 4]) for index in range(words)]
    rcon = 1
    for index in range(words, total):
        word = list(expanded[index - 1])
        if index % words == 0:
            word = [_SBOX[byte] for byte in word[1:] + word[:1]]
            word[0] ^= rcon
            rcon = _xtime(rcon)
        elif words > 6 and index % words == 4:
            word = [_SBOX[byte] for byte in word]
        expanded.append([left ^ right for left, right in zip(expanded[index - words], word)])
    return expanded


def _encrypt_block(schedule: list[list[int]], block: bytes) -> bytes:
    """One AES block, forward direction only.

    The state is a flat list of sixteen bytes in column-major order, so the byte at row r of
    column c is `state[4 * c + r]` — the layout the specification uses, which keeps ShiftRows and
    the round-key XOR readable as index arithmetic instead of as a transpose.
    """
    rounds = len(schedule) // 4 - 1
    state = list(block)
    for column in range(4):
        for row in range(4):
            state[4 * column + row] ^= schedule[column][row]
    for round_number in range(1, rounds + 1):
        substituted = [_SBOX[byte] for byte in state]
        state = [substituted[4 * ((column + row) % 4) + row] for column in range(4) for row in range(4)]
        if round_number != rounds:
            mixed: list[int] = []
            for column in range(4):
                first, second, third, fourth = state[4 * column : 4 * column + 4]
                mixed += [
                    _MUL2[first] ^ _MUL3[second] ^ third ^ fourth,
                    first ^ _MUL2[second] ^ _MUL3[third] ^ fourth,
                    first ^ second ^ _MUL2[third] ^ _MUL3[fourth],
                    _MUL3[first] ^ second ^ third ^ _MUL2[fourth],
                ]
            state = mixed
        base = 4 * round_number
        for column in range(4):
            for row in range(4):
                state[4 * column + row] ^= schedule[base + column][row]
    return bytes(state)


def _keystream_xor(key: bytes, data: bytes) -> bytes:
    """XOR `data` with WinZip's AES-CTR keystream, which is its own inverse.

    Two things are deliberate. The counter blocks are built here because WinZip counts as a
    little-endian integer starting at one, which no standard CTR mode expresses — every library's
    CTR treats the block as one big-endian integer. And the XOR is done a chunk at a time as a
    single pair of big integers rather than byte by byte, because a per-byte loop over a few
    megabytes costs minutes of pure Python before any AES has run.
    """
    schedule = _schedule(key)
    out = bytearray()
    counter = 1
    for offset in range(0, len(data), _CHUNK):
        chunk = data[offset : offset + _CHUNK]
        blocks = (len(chunk) + 15) // 16
        keystream = b"".join(
            _encrypt_block(schedule, number.to_bytes(16, "little")) for number in range(counter, counter + blocks)
        )[: len(chunk)]
        out += (int.from_bytes(chunk, "big") ^ int.from_bytes(keystream, "big")).to_bytes(len(chunk), "big")
        counter += blocks
    return bytes(out)


def _aes_extra(extra: bytes) -> tuple[int, int]:
    """(AES strength, inner compression method) from the 0x9901 field, wherever in `extra` it sits.

    Walked rather than read at a fixed offset: our writer emits this field alone today, and a
    reader that assumed that would break the day a Unicode path or a timestamp field is added in
    front of it.

    The length is checked again inside the match because the loop's guard proves only that the
    four header bytes are there, not the seven more this field's body needs. `struct.error` is not
    a `ValueError`, so without the check a file truncated mid-field escapes what this module
    promises its callers and reaches them as a stack trace.
    """
    offset = 0
    while offset + 4 <= len(extra):
        header_id, size = struct.unpack("<HH", extra[offset : offset + 4])
        if header_id == _EXTRA_AES:
            if offset + 11 > len(extra):
                raise ValueError("the 0x9901 WinZip AES extra field is truncated")
            _version, _vendor, strength, method = struct.unpack("<HHBH", extra[offset + 4 : offset + 11])
            return strength, method
        offset += 4 + size
    raise ValueError("no 0x9901 WinZip AES extra field, so this entry is not AES-encrypted")


def unseal(archive: bytes, password: str) -> tuple[str, bytes]:
    """The single entry's name and its plaintext, or a ValueError naming which check failed.

    Every failure is distinguished, because "it did not work" is useless about a file that arrived
    over a network: a wrong password, a truncated body and an altered one are three different next
    actions, and only the first is the user's own mistake.

    The local file header is read rather than the central directory. They agree in our archives,
    but the local header is what the body follows, so reading the length that describes the bytes
    immediately after it cannot disagree with them.

    What is genuinely checked is the encryption: the outer compression method, the presence and
    length of the 0x9901 field, the AES strength and an inner method that is neither stored nor
    deflate are each refused by name. A single entry, no zip64 and no data descriptor are assumed
    rather than checked. Two of those three assumptions fail safe if broken — zip64 writes
    `0xFFFFFFFF` sizes, which run the body into the central directory and lose the HMAC, and a
    data descriptor zeroes `compressed_size`, which reports the archive truncated — but multiple
    entries do not: only the local header at offset zero is read, so a foreign archive of two
    entries yields the first one and reports success, saying nothing at all about the rest. A
    general WinZip AES reader is a different program; `7z` already is one.

    The inflate is bounded by the declared size rather than left to run. Whoever can hand someone
    an archive and its password can hand them a decompression bomb — the HMAC key derives from
    the password, so authenticity is no barrier to that — and the length check below runs only
    once the inflate is over. `uncompressed_size` is unauthenticated too, so the bound is a
    32-bit field an attacker picks rather than a constant; what it buys is that the failure
    arrives as the named length mismatch instead of a `MemoryError` or an OOM kill.
    """
    if len(archive) < 30:
        raise ValueError("file is too short to hold a zip local file header, so it is not a zip archive")
    (
        signature,
        _version,
        _flags,
        method,
        _time,
        _date,
        _crc,
        compressed_size,
        uncompressed_size,
        name_length,
        extra_length,
    ) = struct.unpack("<IHHHHHIIIHH", archive[:30])
    if signature != _LOCAL_SIGNATURE:
        raise ValueError("no local file header signature, so this is not a zip archive")
    if method != _METHOD_AES:
        raise ValueError(
            f"the entry declares compression method {method}, not {_METHOD_AES}: it is not WinZip AES "
            "encrypted, and an ordinary zip opens with Python's own zipfile module"
        )
    name = archive[30 : 30 + name_length].decode("ascii", "replace")
    strength, inner = _aes_extra(archive[30 + name_length : 30 + name_length + extra_length])
    if strength != _AES_256:
        raise ValueError(f"AES strength {strength}, not {_AES_256}: this script reads AES-256 only")
    body = archive[30 + name_length + extra_length :][:compressed_size]
    if len(body) < _SALT_BYTES + _VERIFIER_BYTES + _AUTH_BYTES:
        raise ValueError("the archive is truncated: the entry is shorter than its own salt and authentication code")
    salt = body[:_SALT_BYTES]
    verifier = body[_SALT_BYTES : _SALT_BYTES + _VERIFIER_BYTES]
    payload = body[_SALT_BYTES + _VERIFIER_BYTES : -_AUTH_BYTES]
    material = hashlib.pbkdf2_hmac("sha1", password.encode(), salt, _ITERATIONS, 2 * _KEY_BYTES + _VERIFIER_BYTES)
    if not hmac.compare_digest(material[2 * _KEY_BYTES :], verifier):
        raise ValueError("wrong password")
    authenticity = hmac.new(material[_KEY_BYTES : 2 * _KEY_BYTES], payload, hashlib.sha1).digest()[:_AUTH_BYTES]
    if not hmac.compare_digest(authenticity, body[-_AUTH_BYTES:]):
        raise ValueError("the authentication code does not match: the archive was corrupted or altered in transit")
    plain = _keystream_xor(material[:_KEY_BYTES], payload)
    if inner == _METHOD_DEFLATE:
        plain = zlib.decompressobj(-15).decompress(plain, uncompressed_size + 1)
    elif inner != _METHOD_STORED:
        raise ValueError(f"inner compression method {inner} is neither stored ({_METHOD_STORED}) nor deflate")
    if len(plain) != uncompressed_size:
        raise ValueError(f"decrypted {len(plain)} bytes but the header declares {uncompressed_size}")
    return name, plain


def main(argv: list[str]) -> int:
    """usage: unseal.py <archive.zip> <password> <output-directory>

    The entry's basename is what gets written, never the name as stored: our own archives carry no
    path, but this file can be pointed at any archive, and an entry called `../../etc/passwd` must
    land in the output directory like any other. `..` is not a usable basename either — it is what
    `a/..` leaves once the path is dropped — so it takes the fallback name that an entry with no
    basename at all takes, rather than naming the output directory's own parent.

    A basename holding a colon or a backslash takes that fallback too. `C:evil` is an ordinary
    POSIX filename and a drive-relative path on Windows, where `out/C:evil` resolves to the current
    directory of drive C: and not to the output directory — and Windows is squarely this script's
    audience, being one of the places whose own archiver refuses the file. The backslash arm cannot
    fire while the separators are folded above it, and is kept so that the two cannot drift apart.

    An existing destination is refused rather than overwritten. `7z`, the tool this stands in for,
    prompts on a collision; there is no one here to prompt, and an entry named `.bashrc` unsealed
    into a home directory would otherwise destroy the file and report success.

    The write is inside the same try as the read because an archive that opens can still fail to
    land: a read-only output directory, a full disk. Those are OSErrors like a missing archive is,
    and the caller is owed the same named exit 1 rather than a traceback. `struct.error` is caught
    beside them because it is not a `ValueError`: every short read this reader can take is named
    already, and one it gains later must still not surface as a stack trace.
    """
    if len(argv) != 4:
        print(f"usage: {Path(argv[0]).name} <archive.zip> <password> <output-directory>", file=sys.stderr)
        return 2
    archive_path, password, output_directory = argv[1], argv[2], argv[3]
    try:
        name, plain = unseal(Path(archive_path).read_bytes(), password)
        component = PurePosixPath(name.replace("\\", "/")).name
        usable = component not in ("", "..") and ":" not in component and "\\" not in component
        destination = Path(output_directory) / (component if usable else "extracted")
        if destination.exists():
            raise ValueError(f"{destination} already exists, and this script will not overwrite it")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(plain)
    except (OSError, ValueError, struct.error, zlib.error) as failure:
        print(f"{archive_path}: {failure}", file=sys.stderr)
        return 1
    print(f"{destination} ({len(plain)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
