"""SQLite online backup and authenticated streaming encryption with a separate installation key."""

import base64
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"PILOT-DB\x01"
BLOCK = 256 * 1024


def _aes(key):
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"pilot/sqlite-backup/v1").derive(
        base64.urlsafe_b64decode(key)
    )
    return algorithms.AES(derived)


def _check(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if (
            db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Повреждённая база данных.")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('settings','vault')"
        ).fetchone():
            raise ValueError("Неизвестный формат базы.")


def encrypt_database(source, output, key):
    source = Path(source).absolute()
    if source.is_symlink() or not source.is_file():
        raise ValueError("Исходная база недоступна.")
    with tempfile.TemporaryDirectory(prefix="pilot-copy-") as directory:
        snapshot = Path(directory) / "snapshot"
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db,
            closing(sqlite3.connect(snapshot)) as copy,
        ):
            db.backup(copy, pages=128)
            copy.execute("PRAGMA journal_mode=DELETE")
        _check(snapshot)
        nonce = os.urandom(12)
        seal = Cipher(_aes(key), modes.GCM(nonce)).encryptor()
        seal.authenticate_additional_data(MAGIC)
        output.write(MAGIC + nonce)
        with snapshot.open("rb") as stream:
            while chunk := stream.read(BLOCK):
                output.write(seal.update(chunk))
        output.write(seal.finalize() + seal.tag)


def backup(source, dest, key):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            encrypt_database(source, stream, key)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def restore(stream, dest, key, *, replace=False):
    """Authenticate and integrity-check a new file before publishing it. Caller stops writers."""
    dest = Path(dest).absolute()
    if dest.is_symlink() or (dest.exists() and not replace):
        raise ValueError("Путь восстановления занят.")
    if stream.read(len(MAGIC)) != MAGIC:
        raise ValueError("Неверный формат резервной копии.")
    nonce = stream.read(12)
    start = stream.tell()
    stream.seek(-16, os.SEEK_END)
    size = stream.tell() - start
    tag = stream.read(16)
    if size < 1:
        raise ValueError("Неполная резервная копия.")
    stream.seek(start)
    unseal = Cipher(_aes(key), modes.GCM(nonce, tag)).decryptor()
    unseal.authenticate_additional_data(MAGIC)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".restore-") as directory:
        tmp = Path(directory) / "sqlite"
        with tmp.open("xb") as out:
            tmp.chmod(0o600)
            while size:
                part = stream.read(min(size, BLOCK))
                if not part:
                    raise ValueError("Неполная резервная копия.")
                out.write(unseal.update(part))
                size -= len(part)
            try:
                out.write(unseal.finalize())
            except InvalidTag:
                raise ValueError("Ключ не подходит или копия повреждена.") from None
            out.flush()
            os.fsync(out.fileno())
        _check(tmp)
        if replace:
            for suffix in ("-wal", "-shm", "-journal"):
                dest.with_name(dest.name + suffix).unlink(missing_ok=True)
            os.replace(tmp, dest)
        else:
            os.link(tmp, dest)
