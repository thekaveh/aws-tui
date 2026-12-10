"""EMR Serverless log streaming.

Resolves the S3 location declared by a job run's
``s3MonitoringConfiguration.logUri``, lists the per-component log
files under it, and streams the gzipped ``stdout/stderr`` bodies
line-by-line through a compiled filter. Used by ``JobRunLogsVM``;
not consumed elsewhere.

S3 boto exceptions raised inside ``list_log_files`` and
``stream_log`` are routed through ``_map_s3_error``, which maps S3's
own error codes and then falls back to the sibling
:func:`aws_tui.domain.emr_serverless.map_boto_error`, so they reach
the VM as typed :class:`ProviderError` subclasses
(``AuthRequiredError`` / ``ProviderUnreachableError`` /
``PermissionDeniedError`` / etc). Without that mapping the VM's
``ProviderError`` clause would never fire and S3 credential /
network failures would surface only as a generic "unexpected error:
…" placeholder, losing the actionable AUTH_REQUIRED / UNREACHABLE
state distinction that every other EMR pane gets for free.
"""

from __future__ import annotations

import asyncio
import inspect
import zlib
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

import botocore.exceptions
import regex  # type: ignore[import-untyped]

from aws_tui.domain.emr_cloudwatch_logs import (
    CloudWatchLogSnapshot,
    CloudWatchLogStream,
    list_cloudwatch_streams,
    read_cloudwatch_events,
)
from aws_tui.domain.emr_serverless import CloudWatchLogConfiguration, map_boto_error
from aws_tui.domain.filesystem import (
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    ProviderUnreachableError,
    ThrottledError,
    ValidationError,
)

if TYPE_CHECKING:
    import aioboto3
    from botocore.config import Config as BotoConfig


_S3_ERROR_CODES: dict[str, type[ProviderError]] = {
    "AccessDenied": PermissionDeniedError,
    "Forbidden": PermissionDeniedError,
    "403": PermissionDeniedError,
    "NoSuchBucket": NotFoundError,
    "NoSuchKey": NotFoundError,
    "NotFound": NotFoundError,
    "404": NotFoundError,
    "SlowDown": ThrottledError,
    "ServiceUnavailable": ProviderUnreachableError,
    "503": ProviderUnreachableError,
}


def _map_s3_error(exc: BaseException) -> ProviderError | None:
    """Map an S3 log read failure, then fall back to the EMR mapper.

    The EMR table knows only the ``...Exception`` codes of the EMR
    Serverless API. S3 reports ``AccessDenied``, ``NoSuchBucket`` and
    ``SlowDown`` instead, which that table would turn into a generic error.
    """
    if isinstance(exc, botocore.exceptions.ClientError):
        error = exc.response.get("Error", {})
        cls = _S3_ERROR_CODES.get(str(error.get("Code", "")))
        if cls is not None:
            return cls(error.get("Message") or str(exc))
    return map_boto_error(exc)


class FilterMode(StrEnum):
    MATCH = "match"
    PASSTHROUGH = "passthrough"


class LogFilterTimeoutError(ValidationError):
    def __init__(self) -> None:
        super().__init__("log filter time limit exceeded; simplify patterns or use Show all")


@dataclass(frozen=True, slots=True)
class LogFilter:
    patterns: tuple[str, ...]
    mode: FilterMode = FilterMode.MATCH
    case_insensitive: bool = True
    _compiled: tuple[Any, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if len(self.patterns) > 64 or any(len(pattern) > 4096 for pattern in self.patterns):
            raise ValueError("log filter permits at most 64 patterns of 4096 characters each")
        # Validate every pattern eagerly so an invalid regex (a
        # stray ``(``, ``[abc``, ``*foo`` etc. in the user's filter
        # text) surfaces as a typed ValueError the modal can catch
        # at Apply time — instead of crashing ``stream_log`` mid-
        # iteration and surfacing through the VM's bottom-of-stack
        # ``except Exception`` as an opaque "unexpected error", with
        # all matches collected so far silently dropped.
        # The regex module is the only engine: the matcher uses it, and a stdlib pre-check
        # refused syntax the matcher accepts (for example \p{Lu}).
        flags = regex.VERSION0 | (regex.IGNORECASE if self.case_insensitive else 0)
        try:
            compiled = tuple(regex.compile(p, flags) for p in self.patterns)
        except (regex.error, RecursionError, OverflowError) as exc:
            raise ValueError(f"invalid regex pattern: {exc}") from exc
        object.__setattr__(self, "_compiled", compiled)

    def matches(self, line: str, *, deadline: float | None = None) -> bool:
        if self.mode is FilterMode.PASSTHROUGH:
            return True
        end = monotonic() + 0.05
        if deadline is not None:
            end = min(end, deadline)
        for pattern in self._compiled:
            remaining = end - monotonic()
            if remaining <= 0:
                raise LogFilterTimeoutError
            try:
                if pattern.search(line, timeout=remaining):
                    return True
            except TimeoutError:
                raise LogFilterTimeoutError from None
        return False

    def with_(
        self,
        *,
        patterns: tuple[str, ...] | None = None,
        mode: FilterMode | None = None,
        case_insensitive: bool | None = None,
    ) -> LogFilter:
        return LogFilter(
            patterns=patterns if patterns is not None else self.patterns,
            mode=mode if mode is not None else self.mode,
            case_insensitive=case_insensitive
            if case_insensitive is not None
            else self.case_insensitive,
        )


DEFAULT_LOG_FILTER: LogFilter = LogFilter(
    patterns=(
        r"ERROR",
        r"FAIL",
        r"Exception",
        r"Caused by",
        r"Traceback",
        r"Killed",
        r"OutOfMemoryError",
    ),
    mode=FilterMode.MATCH,
    case_insensitive=True,
)

_MAX_LOG_DISCOVERY_FILES = 200
_MAX_LOG_DISCOVERY_PAGES = 100


@dataclass(frozen=True, slots=True)
class S3LogLocation:
    """Parsed ``s3://bucket/prefix`` reference. Prefix has no
    leading or trailing slash."""

    bucket: str
    prefix: str


def parse_log_uri(uri: str) -> S3LogLocation:
    # Split at the bucket's end only: a URL parser would treat '#' or '?' in a log prefix as a
    # fragment or query and read a shorter prefix, so the logs of such a run were missed.
    scheme, separator, rest = uri.partition("://")
    if scheme.lower() != "s3" or not separator:
        raise ValueError(f"not an s3:// URI: {uri!r}")
    bucket, _, prefix = rest.partition("/")
    return S3LogLocation(bucket=bucket, prefix=prefix.strip("/"))


class LogFileKind(StrEnum):
    DRIVER_STDOUT = "DRIVER_STDOUT"
    DRIVER_STDERR = "DRIVER_STDERR"
    EXECUTOR_STDOUT = "EXECUTOR_STDOUT"
    EXECUTOR_STDERR = "EXECUTOR_STDERR"
    HIVE_DRIVER_STDOUT = "HIVE_DRIVER_STDOUT"
    HIVE_DRIVER_STDERR = "HIVE_DRIVER_STDERR"
    TEZ_TASK_STDOUT = "TEZ_TASK_STDOUT"
    TEZ_TASK_STDERR = "TEZ_TASK_STDERR"


@dataclass(frozen=True, slots=True)
class LogFile:
    """One log file under the job run's S3 prefix.

    ``key`` is the absolute S3 key; ``kind`` is the parsed role
    (driver vs executor, stdout vs stderr); ``size`` is the
    object's content length in bytes (None if not known yet)."""

    key: str
    kind: LogFileKind
    size: int | None = None


def build_run_prefix(loc: S3LogLocation, application_id: str, job_run_id: str) -> str:
    """Build the S3 key prefix under which a specific run's logs
    live. Format: ``<loc.prefix>/applications/<app>/jobs/<run>``.
    Used as the ListObjectsV2 prefix when enumerating log files."""
    base = f"{loc.prefix}/" if loc.prefix else ""
    return f"{base}applications/{application_id}/jobs/{job_run_id}"


@dataclass(frozen=True, slots=True)
class LogChunk:
    lines: tuple[str, ...]
    bytes_read: int
    lines_scanned: int
    matched_count: int
    truncated: bool


_LINE_BUFFER_BATCH: int = 200
_STREAM_CHUNK_BYTES: int = 64 * 1024
_MAX_DECOMPRESSED_BYTES: int = 256 * 1024 * 1024
_MAX_LINE_BYTES: int = 1024 * 1024


def _classify_key(key: str) -> tuple[LogFileKind | None, int]:
    """Map an S3 key path to a ``LogFileKind`` + sort index.

    Driver-first sort (sort_idx ``0`` and ``1``); executor logs get
    ``2 + executor_idx * 2`` for stdout, ``+1`` for stderr.
    Keys that don't match the expected pattern return ``(None, 0)``
    so the caller skips them silently.
    """
    segments = key.split("/")
    filename = segments[-1]
    stream = (
        "stdout"
        if filename.startswith("stdout")
        else "stderr"
        if filename.startswith("stderr")
        else None
    )
    if stream is None or not filename.endswith(".gz"):
        return None, 0

    for worker, stdout_kind, stderr_kind, base_sort in (
        ("SPARK_DRIVER", LogFileKind.DRIVER_STDOUT, LogFileKind.DRIVER_STDERR, 0),
        ("HIVE_DRIVER", LogFileKind.HIVE_DRIVER_STDOUT, LogFileKind.HIVE_DRIVER_STDERR, 2),
    ):
        if worker in segments:
            return (stdout_kind if stream == "stdout" else stderr_kind), base_sort + (
                stream == "stderr"
            )

    for worker, stdout_kind, stderr_kind, base_sort in (
        ("SPARK_EXECUTOR", LogFileKind.EXECUTOR_STDOUT, LogFileKind.EXECUTOR_STDERR, 10),
        ("TEZ_TASK", LogFileKind.TEZ_TASK_STDOUT, LogFileKind.TEZ_TASK_STDERR, 1000),
    ):
        if worker not in segments:
            continue
        worker_index = segments.index(worker)
        try:
            instance = int(segments[worker_index + 1])
        except (IndexError, ValueError):
            return None, 0
        return (
            stdout_kind if stream == "stdout" else stderr_kind,
            base_sort + instance * 2 + (stream == "stderr"),
        )
    return None, 0


async def list_log_files(
    *,
    session: aioboto3.Session,
    region_name: str | None,
    bucket: str,
    run_prefix: str,
    boto_config: BotoConfig | None = None,
) -> list[LogFile]:
    """List a bounded set of log files under the run's S3 prefix. Returns
    ``LogFile``s with ``kind`` parsed from the key path and ``size``
    from each object's ``Size`` field. Driver-first sort so the
    default selection (``DRIVER_STDERR``) is at a stable index."""
    kwargs: dict[str, object] = {"region_name": region_name}
    if boto_config is not None:
        kwargs["config"] = boto_config
    files: list[tuple[int, LogFile]] = []
    prefix = f"{run_prefix.rstrip('/')}/"
    try:
        async with session.client("s3", **kwargs) as s3:
            next_token: str | None = None
            seen_tokens: set[str] = set()
            page_count = 0
            while True:
                if page_count >= _MAX_LOG_DISCOVERY_PAGES:
                    raise ProviderError("EMR log discovery exceeded the pagination safety limit")
                page_count += 1
                list_kwargs: dict[str, object] = {"Bucket": bucket, "Prefix": prefix}
                if next_token is not None:
                    list_kwargs["ContinuationToken"] = next_token
                resp = await s3.list_objects_v2(**list_kwargs)
                for obj in resp.get("Contents", []):
                    key = obj["Key"]
                    if not key.startswith(prefix):
                        continue
                    relative_key = key[len(prefix) :]
                    kind, sort_idx = _classify_key(relative_key)
                    if kind is None:
                        continue
                    if len(files) >= _MAX_LOG_DISCOVERY_FILES:
                        raise ProviderError("EMR log discovery exceeded the file safety limit")
                    files.append((sort_idx, LogFile(key=key, kind=kind, size=obj.get("Size"))))
                next_token = resp.get("NextContinuationToken")
                if not resp.get("IsTruncated"):
                    break
                if not next_token or next_token in seen_tokens:
                    raise ProviderError(
                        "S3 returned a truncated log listing without a new continuation token"
                    )
                seen_tokens.add(next_token)
    except Exception as exc:
        mapped = _map_s3_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    files.sort(key=lambda pair: pair[0])
    return [f for _, f in files]


async def stream_log(
    *,
    session: aioboto3.Session,
    region_name: str | None,
    log_file: LogFile,
    bucket: str,
    max_bytes: int,
    filter_: LogFilter,
    boto_config: BotoConfig | None = None,
) -> AsyncGenerator[LogChunk, None]:
    """Stream the gzipped body of ``log_file.key`` and yield
    ``LogChunk``s of matched lines in batches of ``_LINE_BUFFER_BATCH``.

    Stops when the gzip stream ends OR when ``bytes_read >= max_bytes``
    (sets ``truncated=True`` on the final chunk so the caller can
    surface a banner). Never loads the full body into memory.
    """
    kwargs: dict[str, object] = {"region_name": region_name}
    if boto_config is not None:
        kwargs["config"] = boto_config
    body: Any = None
    try:
        async with session.client("s3", **kwargs) as s3:
            resp = await s3.get_object(Bucket=bucket, Key=log_file.key)
            body = resp["Body"]
            content_length = resp.get("ContentLength")
            bytes_read = 0
            decompressed_bytes = 0
            truncated = False
            decompressor = zlib.decompressobj(wbits=31)
            pending = bytearray()
            compressed_pending = b""
            lines_scanned = 0
            matched: list[str] = []
            while True:
                remaining_compressed = max_bytes - bytes_read
                if remaining_compressed <= 0 and not compressed_pending:
                    truncated = not (
                        decompressor.eof
                        and type(content_length) is int
                        and bytes_read == content_length
                    )
                    break
                chunk = compressed_pending
                compressed_pending = b""
                if not chunk:
                    chunk = await body.read(min(_STREAM_CHUNK_BYTES, remaining_compressed))
                    bytes_read += len(chunk)
                if not chunk:
                    break
                remaining_decompressed = _MAX_DECOMPRESSED_BYTES - decompressed_bytes
                if remaining_decompressed <= 0:
                    truncated = True
                    break
                try:
                    output = bytearray()
                    member_chunk = chunk
                    output_limit = min(_STREAM_CHUNK_BYTES, remaining_decompressed + 1)
                    while member_chunk:
                        if decompressor.eof:
                            member_chunk = member_chunk.lstrip(b"\0")
                            if not member_chunk:
                                break
                            decompressor = zlib.decompressobj(wbits=31)
                        output.extend(
                            decompressor.decompress(
                                member_chunk,
                                output_limit - len(output),
                            )
                        )
                        if len(output) >= output_limit or not decompressor.eof:
                            compressed_pending = (
                                decompressor.unconsumed_tail or decompressor.unused_data
                            )
                            break
                        member_chunk = decompressor.unused_data
                    raw_output = bytes(output)
                except zlib.error:
                    raise ValidationError("corrupt EMR log gzip stream") from None
                if len(raw_output) > remaining_decompressed:
                    raw_output = raw_output[:remaining_decompressed]
                    truncated = True
                decompressed_bytes += len(raw_output)
                pending.extend(raw_output)
                filter_slice_end = monotonic() + 0.1

                while True:
                    newline = pending.find(b"\n")
                    if newline < 0:
                        break
                    raw_line = bytes(pending[:newline])
                    del pending[: newline + 1]
                    if len(raw_line) > _MAX_LINE_BYTES:
                        truncated = True
                        break
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r")
                    lines_scanned += 1
                    if monotonic() >= filter_slice_end:
                        await asyncio.sleep(0)
                        filter_slice_end = monotonic() + 0.1
                    try:
                        if filter_.matches(line):
                            matched.append(line)
                    except LogFilterTimeoutError:
                        yield LogChunk(
                            lines=tuple(matched),
                            bytes_read=bytes_read,
                            lines_scanned=lines_scanned,
                            matched_count=len(matched),
                            truncated=True,
                        )
                        raise
                    if len(matched) >= _LINE_BUFFER_BATCH:
                        yield LogChunk(
                            lines=tuple(matched),
                            bytes_read=bytes_read,
                            lines_scanned=lines_scanned,
                            matched_count=len(matched),
                            truncated=False,
                        )
                        matched = []
                    if lines_scanned % _LINE_BUFFER_BATCH == 0:
                        # Nonmatching lines also need a cancellation checkpoint.
                        await asyncio.sleep(0)
                if truncated:
                    break
                if len(pending) > _MAX_LINE_BYTES:
                    pending.clear()
                    truncated = True
                    break
                if decompressed_bytes >= _MAX_DECOMPRESSED_BYTES:
                    truncated = True
                    break
                if bytes_read >= max_bytes and not compressed_pending and not decompressor.eof:
                    truncated = True
                    break

            if not truncated:
                try:
                    # flush() takes an initial allocation size, not an output cap.
                    # All compressed input was drained in bounded chunks above.
                    tail = decompressor.flush(_STREAM_CHUNK_BYTES)
                except zlib.error:
                    raise ValidationError("corrupt EMR log gzip stream") from None
                else:
                    pending.extend(tail)
                    decompressed_bytes += len(tail)
            if pending and not truncated:
                if len(pending) > _MAX_LINE_BYTES:
                    pending.clear()
                    truncated = True
                else:
                    line = bytes(pending).decode("utf-8", errors="replace").rstrip("\r")
                    lines_scanned += 1
                    try:
                        if filter_.matches(line):
                            matched.append(line)
                    except LogFilterTimeoutError:
                        yield LogChunk(
                            lines=tuple(matched),
                            bytes_read=bytes_read,
                            lines_scanned=lines_scanned,
                            matched_count=len(matched),
                            truncated=True,
                        )
                        raise
            if not decompressor.eof:
                truncated = True
            yield LogChunk(
                lines=tuple(matched),
                bytes_read=bytes_read,
                lines_scanned=lines_scanned,
                matched_count=len(matched),
                truncated=truncated,
            )
    except ProviderError:
        # Already typed — preserve it untouched so the VM's
        # ``ProviderError`` catch can route via map_provider_error.
        raise
    except Exception as exc:
        mapped = _map_s3_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    finally:
        if body is not None:
            with suppress(Exception):
                await _close_streaming_body(body)


async def _close_streaming_body(body: object) -> None:
    close = getattr(body, "aclose", None)
    if not callable(close):
        close = getattr(body, "close", None)
    if not callable(close):
        return
    result = close()
    if inspect.isawaitable(result):
        await result


@dataclass(frozen=True, slots=True)
class EmrServerlessLogsClient:
    """Domain-layer facade for log fetching. The VM consumes
    this; the session+region+BotoConfig stay below the VM
    layer."""

    session: aioboto3.Session  # aioboto3 is already imported at module level
    region_name: str | None
    boto_config: BotoConfig | None = None  # optional; may be used by callers

    async def list_cloudwatch_streams(
        self,
        *,
        configuration: CloudWatchLogConfiguration,
        application_id: str,
        job_run_id: str,
    ) -> tuple[CloudWatchLogStream, ...]:
        return await list_cloudwatch_streams(
            session=self.session,
            region_name=self.region_name,
            boto_config=self.boto_config,
            configuration=configuration,
            application_id=application_id,
            job_run_id=job_run_id,
        )

    async def read_cloudwatch_events(
        self,
        *,
        log_group_name: str,
        stream_name: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> CloudWatchLogSnapshot:
        return await read_cloudwatch_events(
            session=self.session,
            region_name=self.region_name,
            boto_config=self.boto_config,
            log_group_name=log_group_name,
            stream_name=stream_name,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
        )

    async def list_files(self, *, bucket: str, run_prefix: str) -> list[LogFile]:
        """List log files under the run's S3 prefix."""
        return await list_log_files(
            session=self.session,
            region_name=self.region_name,
            bucket=bucket,
            run_prefix=run_prefix,
            boto_config=self.boto_config,
        )

    async def stream(
        self,
        *,
        log_file: LogFile,
        bucket: str,
        max_bytes: int,
        filter_: LogFilter,
    ) -> AsyncGenerator[LogChunk, None]:
        """Stream the gzipped body of a log file line-by-line.

        ``aclosing`` so that closing this generator closes the inner one.
        ``stream_log`` holds an ``async with session.client("s3", ...)`` open
        across its yields; an abandoned ``async for`` leaves it suspended with a
        live connection and an open ``StreamingBody``, released only whenever
        the async-generator GC hook happens to run.
        """
        async with aclosing(
            stream_log(
                session=self.session,
                region_name=self.region_name,
                log_file=log_file,
                bucket=bucket,
                max_bytes=max_bytes,
                filter_=filter_,
                boto_config=self.boto_config,
            )
        ) as source:
            async for chunk in source:
                yield chunk


class EmrServerlessLogsClientProtocol(Protocol):
    """Connection-owned S3 and CloudWatch read facade consumed by the logs VM."""

    async def list_files(self, *, bucket: str, run_prefix: str) -> list[LogFile]: ...

    def stream(
        self,
        *,
        log_file: LogFile,
        bucket: str,
        max_bytes: int,
        filter_: LogFilter,
    ) -> AsyncGenerator[LogChunk, None]: ...

    async def list_cloudwatch_streams(
        self,
        *,
        configuration: CloudWatchLogConfiguration,
        application_id: str,
        job_run_id: str,
    ) -> tuple[CloudWatchLogStream, ...]: ...

    async def read_cloudwatch_events(
        self,
        *,
        log_group_name: str,
        stream_name: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> CloudWatchLogSnapshot: ...


__all__ = [
    "DEFAULT_LOG_FILTER",
    "EmrServerlessLogsClient",
    "EmrServerlessLogsClientProtocol",
    "FilterMode",
    "LogChunk",
    "LogFile",
    "LogFileKind",
    "LogFilter",
    "S3LogLocation",
    "build_run_prefix",
    "list_log_files",
    "parse_log_uri",
    "stream_log",
]
