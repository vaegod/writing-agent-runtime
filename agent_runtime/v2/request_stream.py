"""Bound the caller independently of blocked network reads or keep-alives."""
from queue import Queue, Empty, Full
from threading import Event, Thread
import time


class RequestStopped(TimeoutError):
    """The request may have reached the provider; its billing is unknown."""


def bounded_stream(client, args, deadline=240, first_chunk_timeout=120, cancelled=None):
    queue, stopped = Queue(maxsize=2), Event()
    streams = []

    def send(kind, value=None):
        while not stopped.is_set():
            try:
                queue.put((kind, value), timeout=.05)
                return
            except Full:
                continue

    def read():
        try:
            with client:
                stream = client.chat.completions.create(**args, stream=True)
                streams.append(stream)
                try:
                    for chunk in stream:
                        if stopped.is_set():
                            break
                        send('chunk', chunk)
                finally:
                    stream.close()
            send('end')
        except Exception as exc:
            send('error', exc)

    def close():
        # Closing a provider socket must not block the caller's deadline.
        for resource in [*streams, client]:
            closer = getattr(resource, 'close', None)
            if closer:
                try:
                    closer()
                except Exception:
                    pass

    reader = Thread(target=read, daemon=True, name='model-stream-reader')
    started, first = time.monotonic(), True
    reader.start()
    try:
        while True:
            remaining = deadline - (time.monotonic()-started)
            if remaining <= 0:
                raise RequestStopped('达到模型请求总时间上限，已停止等待；用量未知')
            if cancelled and cancelled():
                raise RequestStopped('已收到暂停或结束要求，已停止接收；用量未知')
            if first and time.monotonic()-started >= first_chunk_timeout:
                raise RequestStopped('模型未在首数据等待时限内响应；用量未知')
            try:
                kind, value = queue.get(timeout=min(.1, remaining))
            except Empty:
                continue
            if kind == 'error':
                raise value
            if kind == 'end':
                break
            first = False
            yield value
    finally:
        stopped.set()
        if reader.is_alive():
            Thread(target=close, daemon=True, name='model-stream-close').start()

