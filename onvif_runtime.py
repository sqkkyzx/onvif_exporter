"""Bound ONVIF network operations and isolate probe and PTZ execution."""

import asyncio
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial

from onvif import ONVIFCamera, ONVIFError
from onvif.definition import SERVICES
from requests.exceptions import Timeout as RequestsTimeout
from urllib3.exceptions import ReadTimeoutError
from zeep.transports import Transport


class OnvifBusy(Exception):
    """The operation could not start within the local capacity or time limit."""


@dataclass
class OnvifStats:
    waiting: int = 0
    in_flight: int = 0
    queue_full: int = 0
    queue_timeouts: int = 0
    timeouts: int = 0
    tasks: int = 0
    queue_wait: float = 0.0
    duration: float = 0.0


class OnvifPool:
    """Keep waiting requests out of the executor's unbounded work queue."""

    def __init__(self, workers: int, max_waiting: int):
        self._executor = ThreadPoolExecutor(max_workers=workers)
        self._slots = asyncio.BoundedSemaphore(workers)
        self._max_waiting = max_waiting
        self.stats = OnvifStats()

    async def run(self, function, *args, timeout: float):
        stats = self.stats
        if self._slots.locked() and stats.waiting >= self._max_waiting:
            stats.queue_full += 1
            raise OnvifBusy("ONVIF 队列已满")

        loop = asyncio.get_running_loop()
        expires = loop.time() + timeout
        submitted = time.monotonic()
        deadline = submitted + timeout
        stats.waiting += 1
        try:
            async with asyncio.timeout_at(expires):
                await self._slots.acquire()
        except TimeoutError as exc:
            stats.queue_timeouts += 1
            raise OnvifBusy("ONVIF 排队超时") from exc
        finally:
            stats.waiting -= 1

        try:
            started = time.monotonic()
            if started >= deadline:
                stats.queue_timeouts += 1
                raise OnvifBusy("ONVIF 排队超时")
            call = partial(function, *args, deadline=deadline)
            work = loop.run_in_executor(self._executor, call)
        except BaseException:
            self._slots.release()
            raise

        # Cancelling an HTTP handler cannot stop a running synchronous request.
        # Keep the slot reserved until the worker really finishes, even on timeout.
        stats.in_flight += 1
        try:
            async with asyncio.timeout_at(expires):
                return await asyncio.shield(work)
        except TimeoutError:
            stats.timeouts += 1
            raise
        finally:
            if work.done():
                self._finished(submitted, started, work)
            else:
                work.add_done_callback(partial(self._finished, submitted, started))

    def _finished(self, submitted, started, work):
        self.stats.in_flight -= 1
        self.stats.tasks += 1
        self.stats.queue_wait += started - submitted
        self.stats.duration += time.monotonic() - started
        self._slots.release()
        if not work.cancelled():
            work.exception()  # Consume late failures after the HTTP caller has left.

    def shutdown(self):
        self._executor.shutdown(wait=False, cancel_futures=True)


class _PollingCamera(ONVIFCamera):
    def create_events_service(self, from_template=True):
        # onvif-zeep 0.2.12 attempts a PullPoint subscription during discovery.
        # Report the optional service as unavailable before it sends anything.
        raise ONVIFError("Event subscriptions are disabled for polling")


class DeadlineTransport(Transport):
    """A single camera owns this transport for its entire SOAP transaction."""

    def __init__(self, deadline: float, connect_timeout: float, read_timeout: float):
        self.deadline = deadline
        self.limits = (connect_timeout, read_timeout)
        super().__init__(timeout=self.limits, operation_timeout=self.limits)
        # A 307/308 would replay a SOAP POST without checking the deadline again.
        self.session.max_redirects = 0

    @contextmanager
    def _budget(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ONVIF 总时限已到")
        # An optional audio lookup may already have set a smaller temporary limit.
        previous = self.operation_timeout
        connect = min(self.limits[0], previous[0], remaining / 2)
        read = min(self.limits[1], previous[1], remaining - connect)
        self.operation_timeout = (connect, read)
        try:
            yield
        finally:
            self.operation_timeout = previous

    def post(self, address, message, headers):
        with self._budget():
            return super().post(address, message, headers)

    def get(self, address, params, headers):
        with self._budget():
            return super().get(address, params, headers)


def _service_address(url, netloc: str) -> str | None:
    """Pin valid SOAP endpoints to the requested camera, including placeholder hosts."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or any(c.isspace() or c == "\\" for c in url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        # urlsplit validates IPv6 brackets eagerly but ports only on access.
        _ = parsed.port
    except ValueError:
        return None
    return parsed._replace(netloc=netloc).geturl()


@contextmanager
def open_camera(target, port, user, password, *, deadline, connect_timeout, read_timeout):
    transport = DeadlineTransport(deadline, connect_timeout, read_timeout)
    try:
        host = f"[{target}]" if ":" in target else target
        camera = _PollingCamera(host, port, user, password, transport=transport)
        # Invalid optional capabilities must not prevent use of other services.
        netloc = f"{host}:{port}" if port != 80 else host
        camera.xaddrs = {
            namespace: endpoint for namespace, url in camera.xaddrs.items()
            if (endpoint := _service_address(url, netloc)) is not None
        }
        if SERVICES["media"]["ns"] not in camera.xaddrs:
            raise ONVIFError("Media service XAddr is missing or invalid")
        yield camera
        if time.monotonic() >= deadline:
            raise TimeoutError("ONVIF 总时限已到")
    except ONVIFError as exc:
        # Requests wraps body read timeouts in ConnectionError. onvif-zeep
        # then wraps that error again, including during device discovery.
        cause = exc.__context__
        while cause is not None:
            if isinstance(cause, (RequestsTimeout, ReadTimeoutError, TimeoutError)):
                raise TimeoutError("ONVIF 请求超时") from exc
            cause = cause.__context__
        raise
    finally:
        transport.session.close()
