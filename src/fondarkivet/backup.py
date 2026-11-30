"""Back up published releases to Amazon S3 and restore them to R2."""

import json
import logging
from base64 import b64encode
from contextlib import closing
from datetime import UTC, datetime, timedelta
from gzip import GzipFile
from hashlib import file_digest, sha256
from io import BytesIO
from shutil import copyfileobj
from tarfile import TarFile, TarInfo
from tarfile import open as open_tar
from tempfile import TemporaryFile
from typing import BinaryIO

from botocore.exceptions import ClientError

from .r2 import ACTIVE, Conflict, Store, json_bytes, release_objects

LOG = logging.getLogger(__name__)
INVENTORY = "backup.json"


def checksum(file: BinaryIO) -> str:
    file.seek(0)
    digest = b64encode(file_digest(file, "sha256").digest()).decode("ascii")
    file.seek(0)
    return digest


def write_bundle(store: Store, file: BinaryIO, pointer: bytes) -> None:
    manifests = {}

    def remember(key: str) -> bytes:
        content = store.require(key)
        manifests[key] = content
        return content

    keys = release_objects(pointer, remember)
    hashes = {}
    with (
        GzipFile(fileobj=file, mode="wb", mtime=0) as compressed,
        TarFile(fileobj=compressed, mode="w") as archive,
    ):

        def add(key: str, body: bytes) -> None:
            member = TarInfo(key)
            member.size = len(body)
            archive.addfile(member, BytesIO(body))

        add(ACTIVE, pointer)
        hashes[ACTIVE] = sha256(pointer).hexdigest()
        for key in sorted(keys):
            body = manifests[key] if key in manifests else store.require(key)
            add(key, body)
            hashes[key] = sha256(body).hexdigest()
        add(INVENTORY, json_bytes({"version": 1, "sha256": hashes}))


def upload(
    client, bucket: str, key: str, file: BinaryIO, digest: str, **retention
) -> None:
    file.seek(0)
    try:
        result = client.put_object(
            Bucket=bucket,
            Key=key,
            Body=file,
            ContentType="application/gzip",
            IfNoneMatch="*",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=digest,
            **retention,
        )
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        result = client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        # The monthly key preserves the first successful snapshot of the month.
        if (
            key.startswith("monthly/")
            and result.get("ChecksumSHA256")
            and result.get("VersionId") not in (None, "", "null")
        ):
            LOG.info(
                "Monthly backup already exists: %s version %s", key, result["VersionId"]
            )
            return
    if result.get("ChecksumSHA256") != digest or result.get("VersionId") in (
        None,
        "",
        "null",
    ):
        raise ValueError(f"Backup checksum or S3 version could not be verified: {key}")
    LOG.info(
        "Verified S3 backup %s version %s (SHA-256 %s)",
        key,
        result["VersionId"],
        digest,
    )


def backup(store: Store, client, bucket: str, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    pointer = store.require(ACTIVE)
    with TemporaryFile() as file:
        write_bundle(store, file, pointer)
        release_id = json.loads(pointer)["current"].split("/")[1]
        digest = checksum(file)
        upload(
            client, bucket, f"daily/{now:%Y-%m-%d}/{release_id}.tar.gz", file, digest
        )
        upload(
            client,
            bucket,
            f"monthly/{now:%Y-%m}.tar.gz",
            file,
            digest,
            ObjectLockMode="GOVERNANCE",
            ObjectLockRetainUntilDate=now + timedelta(days=366),
        )


def restore_bundle(store: Store, file: BinaryIO) -> None:
    with TemporaryFile() as tar, GzipFile(fileobj=file) as compressed:
        copyfileobj(compressed, tar)
        tar.seek(0)
        with open_tar(fileobj=tar, mode="r:") as archive:
            restore_tar(store, archive)


def restore_tar(store: Store, archive: TarFile) -> None:
    members = {}
    for member in archive:
        if not member.isfile() or member.name in members:
            raise ValueError(f"Unexpected or repeated backup member: {member.name}")
        members[member.name] = member

    def read(key: str) -> bytes:
        if key not in members:
            raise ValueError(f"Backup is missing {key}")
        stream = archive.extractfile(members[key])
        if stream is None:
            raise ValueError(f"Cannot read backup member: {key}")
        with stream:
            return stream.read()

    inventory = json.loads(read(INVENTORY))
    if inventory["version"] != 1:
        raise ValueError("Unsupported backup format")
    pointer = read(ACTIVE)
    keys = release_objects(pointer, read)
    hashes = inventory["sha256"]
    if hashes.keys() != keys | {ACTIVE} or members.keys() != hashes.keys() | {
        INVENTORY
    }:
        raise ValueError("Backup inventory disagrees with release manifests")
    for key, expected in hashes.items():
        if sha256(read(key)).hexdigest() != expected:
            raise ValueError(f"Backup member checksum mismatch: {key}")

    if store.read(ACTIVE) is not None:
        raise ValueError("Restore target already has an active release")
    for key in sorted(keys):
        content = read(key)
        try:
            store.put(key, content)
        except Conflict:
            existing = store.read(key)
            if existing is None or existing[0] != content:
                raise
    store.put(ACTIVE, pointer)
    LOG.info("Activated restored release with %d objects", len(keys))


def restore(
    store: Store, client, bucket: str, key: str, version_id: str | None
) -> None:
    version = {"VersionId": version_id} if version_id else {}
    result = client.get_object(
        Bucket=bucket, Key=key, ChecksumMode="ENABLED", **version
    )
    with closing(result["Body"]) as body, TemporaryFile() as file:
        copyfileobj(body, file)
        if checksum(file) != result.get("ChecksumSHA256"):
            raise ValueError(f"S3 backup checksum mismatch: {key}")
        restore_bundle(store, file)
