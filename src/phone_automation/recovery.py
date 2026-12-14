"""Bound ADB I/O and allow one recovery per observation, never per mutation."""
import socket
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Thread, Timer

from .errors import PhoneError, log, trace_id

TRANSIENT = frozenset({
    "DEVICE_DISCONNECTED", "ADB_TIMEOUT", "ADB_RECEIPT_LOST",
    "UI_UNAVAILABLE", "UI_INVALID_HIERARCHY",
})
_observing = ContextVar("phone_observing", default=None)
_transport = ContextVar("phone_transport", default=None)
_observation_deadline = ContextVar("phone_observation_deadline", default=None)


def transport_deadline(seconds):
    # On Windows before Python 3.13 monotonic() can lag the socket watchdog
    # by a full 15.6 ms tick. Use the high-resolution monotonic clock for both.
    return time.perf_counter() + seconds


@contextmanager
def observation_budget(seconds):
    """Share one monotonic deadline across reads and any recovery they need."""
    outer = _observation_deadline.get()
    deadline = transport_deadline(seconds)
    token = _observation_deadline.set(deadline if outer is None else min(deadline, outer))
    try:
        yield
    finally:
        _observation_deadline.reset(token)


def observation_timeout(timeout=None, *, before_dispatch=False):
    """Cap a per-call timeout without extending a surrounding observation."""
    deadline = _observation_deadline.get()
    if deadline is None:
        return timeout
    available = deadline - time.perf_counter()
    if available <= 0:
        raise PhoneError("OBSERVATION_TIMEOUT", "Observation deadline expired.", retryable=True,
                         **({"dispatched": False} if before_dispatch else {}))
    return available if timeout is None else min(timeout, available)


def observation_expired():
    deadline = _observation_deadline.get()
    return deadline is not None and time.perf_counter() >= deadline


def remaining_time(deadline):
    seconds = observation_timeout(deadline - time.perf_counter())
    if seconds <= 0:
        # Don't let u2's service-start poll consume another 30 seconds by
        # treating an expired outer deadline as a recoverable HTTP timeout.
        raise PhoneError("ADB_TIMEOUT", "ADB transport deadline expired.", retryable=True)
    return seconds


@contextmanager
def transport_budget(timeout):
    """Share one deadline across negotiation, protocol reads and HTTP or shell.

    A socket timeout alone measures inactivity. Interrupt this call's sockets
    if a slow stream or a library resetting settimeout outlives the deadline.
    """
    timeout = observation_timeout(timeout)
    deadline = transport_deadline(timeout)
    sockets = []

    def stop_io():
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = Timer(timeout, stop_io)
    timer.daemon = True
    token = _transport.set((deadline, sockets, timer))

    def response_timeout():
        # Transports using a preconnected socket skip the ADB negotiation.
        # Otherwise the HTTP client gets only the budget left after it.
        seconds = remaining_time(deadline)
        return seconds if sockets else observation_timeout(timeout)

    try:
        yield response_timeout
    finally:
        timer.cancel()
        _transport.reset(token)


def open_connection(connect, timeout):
    """Bound even adbutils' constructor, which can wait on DNS or start-server.

    Only connection establishment can outlive the caller. No command or
    device selection runs on the worker. Close late sockets without using them.
    """
    deadline, sockets, timer = _transport.get() or (transport_deadline(timeout), None, None)
    limit = min(timeout, remaining_time(deadline))
    result = Future()

    def open_socket():
        try:
            connection = connect(timeout=limit)
        except Exception as exc:  # noqa: BLE001 - propagate connector failures to the calling thread
            if result.set_running_or_notify_cancel():
                result.set_exception(exc)
        else:
            if result.set_running_or_notify_cancel():
                result.set_result(connection)
            else:
                connection.close()

    Thread(target=open_socket, daemon=True).start()
    try:
        connection = result.result(timeout=min(limit, remaining_time(deadline)))
    except (FutureTimeout, PhoneError) as exc:
        # Completion raced the timeout. A worker past the cancellation
        # check has already finished establishing its connection.
        if not result.cancel() and result.exception() is None:
            result.result().close()
        if isinstance(exc, PhoneError):
            raise
        raise TimeoutError("ADB connection timed out") from exc
    try:
        sock = connection.conn
        sock.settimeout(min(limit, remaining_time(deadline)))
        if sockets is not None:
            sockets.append(sock)
            if len(sockets) == 1:
                timer.interval = remaining_time(deadline)
                timer.start()
        return connection
    except Exception:
        connection.close()
        raise


def observe(device, name, read):
    """Only wrap side-effect-free reads. Rebuild the whole snapshot after reconnect.

    For example, a timeout reading the display after a successful XML dump must
    discard that XML, not silently combine it with the new transport's display.
    """
    def read_once():
        observation_timeout()
        result = read()
        observation_timeout()
        return result

    if _observing.get() is device:
        return read_once()
    token = _observing.set(device)
    try:
        try:
            return read_once()
        except PhoneError as initial:
            if initial.code not in TRANSIENT or not initial.retryable:
                raise
            # Preserve explicit device-state reports. A transport timeout at
            # the observation deadline must not start another connection.
            if initial.code == "DEVICE_DISCONNECTED" and observation_expired():
                raise
            observation_timeout()
            log.info("trace=%s recover_read=%s cause=%s", trace_id.get(), name, initial.code)
            try:
                ready = device.recover()
                if ready is True:
                    return read_once()
            except PhoneError as final:
                final.details["recovery"] = {"operation": name, "cause": initial.code, "attempts": 1}
                if final.code == "ADB_TIMEOUT":
                    observation_timeout()
                raise
            # An adapter that cannot positively confirm the original connection
            # must never fall through to automatic device selection.
            raise
    finally:
        _observing.reset(token)
