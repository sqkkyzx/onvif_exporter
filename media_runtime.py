"""Bounded, independent refresh paths for video frames and audio samples."""

import asyncio
import hmac
import json
import logging
import multiprocessing
import os
import random
import secrets
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from functools import partial
from threading import Event
from urllib.parse import parse_qsl, urlsplit

from audio_analysis import sync_detect_audio_candidates

logger = logging.getLogger("uvicorn.error")


def stream_identity(uri):
    # Keep routing parameters (for example channel and subtype), but ignore
    # rotating ticket values. The identity is only used as input to an HMAC.
    parts = urlsplit(uri)
    ephemeral = {"ticket", "token", "access_token", "expires", "signature", "session", "sessionid"}
    route = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
             if name.lower() not in ephemeral]
    return parts.scheme, parts.hostname, parts.port, parts.path, route


def _quiet_decoder():
    # Native RTSP errors bypass Python logging and can contain full URLs.
    # Only the dedicated decoder child redirects stderr.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 2)


class VideoPool:
    """Only the event loop replaces a broken pool, once per generation."""

    def __init__(self, workers, max_tasks, timeout=45.0):
        if not 0 < timeout < float("inf"):
            raise ValueError("视频解码任务时限必须是大于 0 的有限秒数")
        self.workers = workers
        self.max_tasks = max_tasks
        self.timeout = timeout
        self.executor = None
        self._closed = False
        self.failures = 0
        self.timeouts = 0
        self.restarts = 0

    def _create(self):
        return ProcessPoolExecutor(
            max_workers=self.workers,
            max_tasks_per_child=self.max_tasks,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_quiet_decoder,
        )

    async def run(self, function, uri):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        for attempt in range(2):
            if self._closed:
                raise RuntimeError("CV 解码进程池已关闭")
            # A crash retry can use only what remains of the original budget.
            if loop.time() >= deadline:
                self.timeouts += 1
                raise TimeoutError("CV 解码任务超时")
            if self.executor is None:
                self.executor = self._create()
                if self.failures or self.timeouts:
                    self.restarts += 1
            pool = self.executor
            watchdog = asyncio.timeout_at(deadline)
            try:
                async with watchdog:
                    try:
                        return await loop.run_in_executor(pool, function, uri)
                    except asyncio.CancelledError:
                        # kill_workers cancels pending futures too. Losing a queued
                        # job to a sibling's timeout must not retire this worker.
                        if asyncio.current_task().cancelling() or self.executor is pool:
                            raise
                        raise BrokenProcessPool("CV 解码进程池已更换") from None
            except TimeoutError:
                if watchdog.expired():
                    self.timeouts += 1
                    if self.executor is pool:
                        # Cancelling a Future cannot interrupt a native decoder.
                        self.executor = None
                        pool.kill_workers()
                        logger.warning("CV 解码任务超时，已终止该进程池")
                raise
            except BrokenProcessPool:
                # No await between the identity check and detaching this pool.
                if self.executor is pool:
                    self.executor = None
                    self.failures += 1
                    pool.shutdown(wait=False)
                    logger.warning("CV 解码进程池失效，下一次提交将自动重建")
                if attempt:
                    raise

    def close(self):
        self._closed = True
        if self.executor is not None:
            pool = self.executor
            self.executor = None
            pool.kill_workers()


@dataclass(frozen=True)
class Sample:
    value: object = None
    age: float = -1

    @property
    def valid(self):
        return self.value is not None


class Cache:
    def __init__(self, ttl, limit):
        self.ttl = ttl
        self.limit = limit
        self.entries = {}

    def put(self, key, value):
        # Insertion order is refresh order. Bound memory on every write.
        self.entries.pop(key, None)
        self.entries[key] = (time.monotonic(), value)
        if len(self.entries) > self.limit:
            self.entries.pop(next(iter(self.entries)))

    def read(self, key, now):
        if key not in self.entries:
            return Sample()
        recorded, value = self.entries[key]
        age = now - recorded
        return Sample(value if age < self.ttl else None, age)

    def clean(self, now):
        while self.entries:
            oldest = next(iter(self.entries))
            if now - self.entries[oldest][0] < self.ttl:
                break
            self.entries.pop(oldest)


class Jobs:
    def __init__(self, capacity):
        self.queue = asyncio.Queue(maxsize=capacity)
        self.active = set()
        self.dropped = 0
        self.failures = 0
        self.tasks = 0
        self.successes = 0
        self.timeouts = 0
        self.queue_wait = 0.0
        self.duration = 0.0

    def submit(self, key, payload):
        if key in self.active:
            return "pending"
        try:
            self.queue.put_nowait((key, payload, time.monotonic()))
        except asyncio.QueueFull:
            self.dropped += 1
            return "queue_full"
        # put_nowait and add both run in the same loop turn.
        self.active.add(key)
        return "queued"

    async def worker(self, run):
        while True:
            key, payload, submitted = await self.queue.get()
            started = time.monotonic()
            try:
                success = await run(key, payload)
            except Exception as exc:  # noqa: BLE001 - one failed job must not retire a worker
                self.failures += 1
                success = False
                logger.warning("后台任务 %s 失败 (%s)", run.__name__, type(exc).__name__)
            finally:
                self.active.discard(key)
                self.queue.task_done()
                del payload
            # Count completed jobs once. Cancelling a worker at shutdown is not a failure.
            self.tasks += 1
            self.successes += int(bool(success))
            self.queue_wait += started - submitted
            self.duration += time.monotonic() - started

    def drain(self):
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        self.active.clear()


@dataclass(frozen=True)
class MediaSnapshot:
    stream: Sample
    image: Sample
    audio: Sample
    video_state: str
    audio_state: str


class MediaRuntime:
    def __init__(self, *, video_fn, video_workers, max_tasks, video_queue_size, video_timeout=45.0,
                 audio_fn, audio_workers, audio_queue_size, stream_ttl, analysis_ttl,
                 refresh_after, cache_limit, clean_interval, image_enabled=True):
        self.video_fn = video_fn
        self._audio_stop = Event()
        # Keep the one-argument callable interface for injected audio backends.
        self.audio_fn = (
            partial(audio_fn, stop_event=self._audio_stop)
            if audio_fn is sync_detect_audio_candidates else audio_fn
        )
        self.video_workers = video_workers
        self.audio_workers = audio_workers
        self.video_pool = VideoPool(video_workers, max_tasks, timeout=video_timeout)
        self.audio_pool = ThreadPoolExecutor(max_workers=audio_workers) if audio_workers else None
        self.video_jobs = Jobs(video_queue_size)
        self.audio_jobs = Jobs(audio_queue_size)
        self.streams = Cache(stream_ttl, cache_limit)
        self.images = Cache(analysis_ttl, cache_limit)
        self.audio = Cache(analysis_ttl, cache_limit)
        self._video_scrapes = {}
        self._audio_scrapes = {}
        self._scrape_limit = cache_limit
        self.refresh_after = refresh_after
        self.image_enabled = image_enabled
        self.clean_interval = clean_interval
        self.next_clean = 0
        self.workers = []
        self._secret = secrets.token_bytes(32)

    def key(self, *parts):
        # Never use a password or full stream URL as a dictionary key or log label.
        return hmac.digest(self._secret, json.dumps(parts).encode(), "sha256").hex()

    def _scrape_interval(self, history, key, now):
        # Keep only the cache HMAC and the most recent observation, including
        # cold starts. An unseen key has no interval to extrapolate yet.
        previous = history.pop(key, now)
        history[key] = now
        if len(history) > self._scrape_limit:
            history.pop(next(iter(history)))
        return now - previous

    def _due(self, sample, ttl, interval):
        # Anticipate the next scrape without extending the hard TTL in Cache.read.
        return not sample.valid or sample.age >= self.refresh_after or sample.age + interval >= ttl

    def start(self):
        for count, jobs, fn in (
            (self.video_workers, self.video_jobs, self._video),
            (self.audio_workers, self.audio_jobs, self._audio),
        ):
            self.workers.extend(asyncio.create_task(jobs.worker(fn)) for _ in range(count))

    async def close(self):
        # Cancelling the asyncio waiter alone cannot stop a running worker thread.
        self._audio_stop.set()
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.video_jobs.drain()
        self.audio_jobs.drain()
        self._video_scrapes.clear()
        self._audio_scrapes.clear()
        self.workers.clear()
        self.video_pool.close()
        if self.audio_pool:
            self.audio_pool.shutdown(wait=False, cancel_futures=True)

    def snapshot(self, key, uri, candidates):
        now = time.monotonic()
        if now >= self.next_clean:
            for cache in (self.streams, self.images, self.audio):
                cache.clean(now)
            self.next_clean = now + self.clean_interval

        interval = self._scrape_interval(self._video_scrapes, key, now)
        stream = self.streams.read(key, now)
        image = self.images.read(key, now)
        video_state = "cached"
        image_due = self.image_enabled and stream.value and self._due(image, self.images.ttl, interval)
        if key in self.video_jobs.active or self._due(stream, self.streams.ttl, interval) or image_due:
            video_state = self.video_jobs.submit(key, uri)

        audio, audio_state = Sample(), "disabled"
        if self.audio_pool:
            audio_state = "unavailable"
            if candidates:
                # A different set of advertised sources should not inherit old audio.
                audio_key = self.key(key, [(c["profile_token"], stream_identity(c["uri"])) for c in candidates])
                interval = self._scrape_interval(self._audio_scrapes, audio_key, now)
                audio = self.audio.read(audio_key, now)
                audio_state = "cached"
                if audio_key in self.audio_jobs.active or self._due(audio, self.audio.ttl, interval):
                    audio_state = self.audio_jobs.submit(audio_key, candidates)
        return MediaSnapshot(stream, image, audio, video_state, audio_state)

    async def _video(self, key, uri):
        await asyncio.sleep(random.uniform(0.5, 2.0))
        try:
            result = await self.video_pool.run(self.video_fn, uri)
        except Exception:
            # A worker failure provides no evidence that the camera is down.
            self.streams.entries.pop(key, None)
            self.images.entries.pop(key, None)
            raise
        self.streams.put(key, result["stream_exists"])
        if result["stream_exists"] and result["analysis"]:
            self.images.put(key, result["analysis"])
        else:
            self.images.entries.pop(key, None)
        return result["stream_exists"]

    async def _audio(self, key, candidates):
        if self._audio_stop.is_set():
            return
        try:
            result, attempts = await asyncio.get_running_loop().run_in_executor(
                self.audio_pool, self.audio_fn, candidates
            )
        except Exception:
            self.audio.entries.pop(key, None)
            raise
        # Cache failed attempts too, without manufacturing a volume reading.
        if not self._audio_stop.is_set():
            if attempts and attempts[-1].get("deadline_exceeded"):
                self.audio_jobs.timeouts += 1
            self.audio.put(key, result or {})
            return bool(result and result.get("audio_probe_success"))
