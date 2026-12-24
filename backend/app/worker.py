"""Shared extraction worker. PostgreSQL is authoritative, ntfy only wakes a listener."""

import hmac
import json
import logging
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.request import Request, urlopen

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal
from app.extraction.pipeline import JobCanceled, run_job
from app.extraction.providers import GeminiProvider, build_provider
from app.models import ExtractionJob, JobStatus

log = logging.getLogger("worker")
GRACE = 45
HEARTBEAT = 20
LEASE = 180
WAKE = threading.Event()
LOCAL = threading.local()
J = ExtractionJob


def channel():
    """Domain-separated opaque rendezvous. No database URL or key sent to ntfy."""
    s = get_settings()
    if s.storage_backend != "s3" or not s.s3_secret_access_key:
        return None
    key = s.s3_secret_access_key.encode()
    purpose = ("examforge-wake-v1/" + s.s3_bucket).encode()
    return "https://ntfy.sh/ef-" + hmac.digest(key, purpose, "sha256").hex()[:40]


def notify():
    req = Request(channel(), data=b"wake", headers={"Cache": "no", "Firebase": "no"})
    with urlopen(req, timeout=5) as response:
        response.read(4096)


def listen(signal, stop, report):
    """No polling Neon while idle. No commands or parameters accepted over this channel."""
    pause = 3
    last = -60
    while not stop.is_set():
        try:
            with urlopen(channel() + "/json", timeout=110) as stream:
                report("Wake channel connected")
                pause = 3
                for line in stream:
                    if stop.is_set():
                        return
                    msg = json.loads(line)
                    if (
                        msg.get("event") == "message"
                        and msg.get("message") == "wake"
                        and time.monotonic() - last >= 5
                    ):
                        signal.set()
                        last = time.monotonic()
        except Exception as exc:
            report("Wake reconnect: " + type(exc).__name__)
        stop.wait(pause)
        pause = min(pause * 2, 30)


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _clock(db):
    return _utc(db.scalar(select(func.now())))


def claim_next(*, dell=False, backup=False):
    """Reserve each new job for the laptop before allowing Render to claim it."""
    with SessionLocal() as db:
        now = _clock(db)
        stmt = select(J).where(J.status == JobStatus.queued)
        if backup:
            stmt = stmt.where(J.created_at <= now - timedelta(seconds=GRACE))
        if dell:
            stmt = stmt.where(J.stage != "backup")
        job = db.scalars(
            stmt.order_by(J.id).limit(1).with_for_update(skip_locked=True)
        ).first()
        if job is None:
            return None
        name = "Dell" if dell else "Render"
        token = ("Dell7420:" if dell else "Render:") + secrets.token_hex(12)
        prior = (job.stats or {}).get("monitor", {})
        info = {
            "worker": name,
            "heartbeat": now.timestamp(),
            "queue_s": max(0, int((now - _utc(job.created_at)).total_seconds())),
            "takeovers": prior.get("takeovers", 0),
        }
        job.status, job.worker_id, job.started_at = JobStatus.running, token, now
        job.stage, job.progress, job.error = "starting", 0.0, None
        job.stats = {"monitor": info}
        jid = job.id
        db.commit()
        if backup:
            log.warning("Render backup claimed job %s after %ss, takeovers=%s",
                        jid, info["queue_s"], info["takeovers"])
        LOCAL.__dict__.setdefault("claims", {})[jid] = token
        return jid


class Monitor:
    def __init__(self, info):
        self.lock = threading.RLock()
        self.local = threading.local()
        self.info = dict(info)
        self.stage = "starting"
        self.times = {}
        self.active = {}
        self.history = []
        self.count = self.retries = self.errors = 0
        self.since = self.start = time.monotonic()

    def change(self, stage):
        with self.lock:
            if self.stage != stage:
                t = time.monotonic()
                self.times[self.stage] = self.times.get(self.stage, 0) + t - self.since
                self.since, self.stage = t, stage

    def snapshot(self, now):
        with self.lock:
            t = time.monotonic()
            stages = dict(self.times)
            stages[self.stage] = stages.get(self.stage, 0) + t - self.since
            return dict(
                self.info,
                heartbeat=now.timestamp(),
                elapsed_s=round(t - self.start, 1),
                stage=self.stage,
                stages={k: round(v, 2) for k, v in stages.items()},
                calls=self.count,
                retries=self.retries,
                errors=self.errors,
                active=[
                    dict(item, seconds=round(t - began, 1))
                    for began, item in self.active.values()
                ],
                recent=self.history[-30:],
            )

    def attach(self, provider):
        if not isinstance(provider, GeminiProvider):
            return
        original = provider._generate
        generate = provider.client.models.generate_content

        def logical(model, contents, schema, *args, **kwargs):
            self.local.kind = schema.__name__
            self.local.attempt = 0
            if self.local.kind == "ChunkExtraction" and self.stage == "profiling":
                self.change("extracting")
            return original(model, contents, schema, *args, **kwargs)

        def timed(*args, **kwargs):
            self.local.attempt = getattr(self.local, "attempt", 0) + 1
            began = time.monotonic()
            with self.lock:
                self.count += 1
                self.retries += int(self.local.attempt > 1)
                n = self.count
                item = {
                    "call": n,
                    "model": kwargs.get("model", ""),
                    "kind": getattr(self.local, "kind", ""),
                    "attempt": self.local.attempt,
                }
                self.active[n] = (began, item)
            result = "ok"
            try:
                return generate(*args, **kwargs)
            except Exception as exc:
                code = getattr(exc, "code", None)
                result = str(code) if isinstance(code, int) else type(exc).__name__
                raise
            finally:
                with self.lock:
                    self.active.pop(n, None)
                    self.errors += int(result != "ok")
                    self.history.append(
                        dict(
                            item,
                            result=result,
                            seconds=round(time.monotonic() - began, 2),
                        )
                    )

        provider._generate = logical
        provider.client.models.generate_content = timed


class LostLease(Exception):
    pass


def owner(db, jid, token):
    row = db.execute(
        select(J.worker_id, J.status).where(J.id == jid).with_for_update()
    ).first()
    return row and row.worker_id == token and row.status == JobStatus.running


def beat(jid, token, monitor, stop):
    while not stop.wait(HEARTBEAT):
        try:
            with SessionLocal() as db:
                job = db.scalar(
                    select(J).where(J.id == jid).with_for_update(skip_locked=True)
                )
                if job is None:
                    continue
                if job.worker_id != token or job.status != JobStatus.running:
                    return
                job.stats = dict(job.stats or {}, monitor=monitor.snapshot(_clock(db)))
                if job.stage == "profiling" and monitor.stage == "extracting":
                    job.stage, job.progress = "extracting", 0.10
                db.commit()
        except Exception as exc:
            log.warning("Heartbeat %s: %s", jid, type(exc).__name__)


def process(job_id):
    expected = getattr(LOCAL, "claims", {}).pop(job_id, None)
    with SessionLocal() as db:
        job = db.get(J, job_id)
        if not job or job.status != JobStatus.running:
            return
        token = job.worker_id
        if expected != token or not token:
            return
        monitor = Monitor((job.stats or {}).get("monitor", {}))
        stop = threading.Event()

        @event.listens_for(db, "before_commit")
        def guard(session):
            # Lock/check before every pipeline commit, including automatic publishing.
            if not owner(session, job_id, token):
                raise LostLease()
            monitor.change(job.stage)
            job.stats = dict(job.stats or {}, monitor=monitor.snapshot(_clock(session)))

        pulse = threading.Thread(
            target=beat, args=(job_id, token, monitor, stop), daemon=True
        )
        pulse.start()
        try:
            try:
                db.rollback()
                provider = build_provider(get_settings())
                monitor.attach(provider)
                run_job(db, job, provider=provider)
                job.status, job.stage, job.progress = JobStatus.completed, "done", 1.0
            except (LostLease, JobCanceled):
                db.rollback()
                return
            except Exception as exc:
                db.rollback()
                if not owner(db, job_id, token):
                    return
                log.error("Job %s failed (%s)", job_id, type(exc).__name__)
                job.status, job.error = (
                    JobStatus.failed,
                    f"{type(exc).__name__}: {exc}"[:4000],
                )
            job.finished_at = datetime.now(UTC)
            db.commit()
        except LostLease:
            db.rollback()
        finally:
            stop.set()
            event.remove(db, "before_commit", guard)
            with SessionLocal() as closing:
                closing.query(J).filter(
                    J.id == job_id,
                    J.worker_id == token,
                    J.status == JobStatus.canceled,
                    J.finished_at.is_(None),
                ).update({"finished_at": datetime.now(UTC)})
                closing.commit()


def requeue_stale():
    with SessionLocal() as db:
        now = _clock(db)
        for job in db.scalars(
            select(J)
            .where(J.status == JobStatus.running)
            .with_for_update(skip_locked=True)
        ):
            info = (job.stats or {}).get("monitor", {})
            last = info.get("heartbeat")
            if last is None:
                if not job.started_at or now - _utc(job.started_at) < timedelta(
                    hours=1
                ):
                    continue
            elif now.timestamp() - last < LEASE:
                continue
            if (job.stats or {}).get("saved") is not None or "applied" in (
                job.stats or {}
            ):
                job.status, job.progress, job.stage, job.finished_at = (
                    JobStatus.completed,
                    1.0,
                    "done",
                    now,
                )
                continue
            info = dict(info, takeovers=info.get("takeovers", 0) + 1)
            if info["takeovers"] > 2:
                job.status, job.error, job.finished_at = (
                    JobStatus.failed,
                    "Worker disconnected repeatedly",
                    now,
                )
            else:
                job.status, job.stage, job.worker_id = JobStatus.queued, "backup", None
                job.progress = 0
            job.stats = {"monitor": info}
        db.commit()


def queued(db, ctx, instances):
    if any(isinstance(obj, J) for obj in db.new):
        db.info.setdefault("wake_extraction", []).extend(
            obj for obj in db.new if isinstance(obj, J)
        )


# Wake immediately even when Render's single processing thread is occupied.
MARKER = "worker-signals/dell-v1.bin"


def marker_client():
    import boto3
    from botocore.config import Config
    s = get_settings()
    return boto3.client(
        "s3", endpoint_url=s.s3_endpoint_url, region_name=s.s3_region,
        aws_access_key_id=s.s3_access_key_id, aws_secret_access_key=s.s3_secret_access_key,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required",
                      connect_timeout=3, read_timeout=5, retries={"max_attempts": 0}),
    )


_marker_lock = threading.Lock()
_marker_seen = {}
_marker_busy = False
_marker_wait = 0.0


def _put_marker(keys):
    global _marker_busy, _marker_wait
    success = False
    try:
        marker_client().put_object(Bucket=get_settings().s3_bucket, Key=MARKER,
                                   Body=secrets.token_bytes(16), ContentType="application/octet-stream")
        success = True
        log.info("Dell storage wake sent")
    except Exception as exc:
        log.warning("Dell storage wake failed (%s)", type(exc).__name__)
    finally:
        with _marker_lock:
            now = time.monotonic()
            if success:
                _marker_seen.update(dict.fromkeys(keys, now))
            else:
                _marker_wait = now + 6
            _marker_busy = False


def storage_signal(ids):
    global _marker_busy
    with _marker_lock:
        now = time.monotonic()
        for key, sent in list(_marker_seen.items()):
            if now - sent > 120:
                del _marker_seen[key]
        keys = set(ids).difference(_marker_seen)
        if not keys or _marker_busy or now < _marker_wait:
            return
        _marker_busy = True
    try:
        threading.Thread(target=_put_marker, args=(keys,), daemon=True).start()
    except Exception:
        with _marker_lock:
            _marker_busy = False
        log.warning("Storage wake thread unavailable")


_signal_lock = threading.Lock()
_recent = {}
_next_send = 0.0
_in_flight = False


def _deliver():
    global _next_send, _in_flight
    delay = 10
    try:
        notify()
    except Exception as exc:
        code = getattr(exc, "code", None)
        delay = 6
        if code == 429:
            delay = 20
        elif code in (400, 401, 403, 404):
            delay = GRACE
        headers = getattr(exc, "headers", None)
        retry = headers.get("Retry-After") if headers else None
        if retry:
            try:
                from email.utils import parsedate_to_datetime
                wait = int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp() - time.time()
                delay = max(delay, wait)
            except (TypeError, ValueError, OverflowError, AttributeError):
                pass
        log.warning("Dell wake failed: %s HTTP %s, next eligible in %.0fs",
                    type(exc).__name__, code or "-", delay)
    finally:
        with _signal_lock:
            _next_send = time.monotonic() + delay
            _in_flight = False


def signal_queue(ids):
    """Retry only while the existing queue scan still sees unclaimed work."""
    global _in_flight
    if not channel():
        return
    storage_signal(ids)
    with _signal_lock:
        now = time.monotonic()
        for key in list(_recent):
            if now - _recent[key][0] > 120:
                del _recent[key]
        if _in_flight or now < _next_send:
            return
        eligible = []
        for key in set(ids):
            first, count = _recent.get(key, (now, 0))
            if count < 4 and now-first < GRACE-5:
                eligible.append((key, first, count+1))
        if not eligible:
            return
        for key, first, count in eligible:
            _recent[key] = (first, count)
        _in_flight = True
    try:
        threading.Thread(target=_deliver, daemon=True).start()
    except Exception:
        with _signal_lock:
            _in_flight = False
        raise


def committed(db):
    jobs = db.info.pop("wake_extraction", [])
    if jobs:
        WAKE.set()
        try:
            signal_queue([j.id for j in jobs])
        except Exception:
            log.warning("Wake unavailable, continuing with backup")


def run_forever(stop=None, poll_seconds=2.0):
    stop = stop or threading.Event()
    last_sweep = 0
    while not stop.is_set():
        WAKE.clear()
        try:
            if time.monotonic() - last_sweep >= 30 or not last_sweep:
                requeue_stale()
                last_sweep = time.monotonic()
            with SessionLocal() as db:
                rows = db.execute(
                    select(J.id, J.stage, J.status).where(
                        J.status.in_([JobStatus.queued, JobStatus.running])
                    )
                ).all()
            waiting = {
                r.id
                for r in rows
                if r.status == JobStatus.queued and r.stage != "backup"
            }
            if waiting and channel():
                signal_queue(waiting)
            if any(r.status == JobStatus.queued for r in rows):
                jid = claim_next(backup=bool(channel()))
                if jid is not None:
                    process(jid)
                    continue
                delay = poll_seconds
            else:
                delay = (
                    20
                    if rows
                    else (
                        1800
                        if stop is not None
                        and event.contains(Session, "after_commit", committed)
                        else poll_seconds
                    )
                )
            WAKE.wait(delay)
        except Exception as exc:
            log.warning("Worker retry: %s", type(exc).__name__)
            stop.wait(10)


def start_embedded(count=None):
    if not event.contains(Session, "before_flush", queued):
        event.listen(Session, "before_flush", queued)
        event.listen(Session, "after_commit", committed)
        event.listen(
            Session, "after_rollback", lambda db: db.info.pop("wake_extraction", None)
        )
    count = max(1, count or get_settings().worker_count)
    stop = threading.Event()
    for i in range(count):
        threading.Thread(
            target=run_forever,
            args=(stop,),
            daemon=True,
            name=f"extraction-worker-{i + 1}",
        ).start()
    return stop


if __name__ == "__main__":
    from app.db import Base, engine

    Base.metadata.create_all(engine)
    run_forever(poll_seconds=2)
