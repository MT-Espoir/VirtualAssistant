"""Đầu nhận audio qua WebSocket cho thiết bị ngoại vi (ESP32 + INMP441).

Nhận luồng raw binary PCM 16-bit signed little-endian (mặc định 16 kHz, mono) qua
WebSocket và cung cấp giao diện tương thích `audio_source` của `Recorder`
(`open()` -> stream có `read()`, `get_read_available()`, `stop_stream()`, `close()`,
và `terminate()`).

Thiết kế để:
- Khởi động không bị treo khi ESP32 chưa kết nối (trả silence đúng nhịp chunk).
- Không lệch byte int16 nếu gói mạng lẻ byte; giới hạn buffer ~2s chống trễ tích lũy.
- Tự thay thế kết nối cũ nếu ESP32 reboot/reconnect mà chưa đóng socket cũ.
"""

import asyncio
import hmac
import threading
import time
from urllib.parse import parse_qs, urlsplit

from utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SAMPLE_WIDTH = 2   # PCM int16 LE = 2 bytes/mẫu


def _extract_path_and_token(ws):
    """Đọc đường dẫn và token từ handshake WS (tương thích websockets >= 13)."""
    req = getattr(ws, "request", None)
    raw_path = getattr(req, "path", None) if req is not None else getattr(ws, "path", "/")
    parsed = urlsplit(raw_path or "/")
    path = parsed.path or "/"

    token = ""
    if req is not None:
        try:
            auth = req.headers.get("Authorization") or req.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        except Exception:
            pass
    if not token:
        query = parse_qs(parsed.query)
        values = query.get("token")
        if values:
            token = values[0].strip()
    return path, token


class WsAudioStream:
    """Stream giả lập PyAudio đọc từ ring buffer chung của `WsAudioSource`."""

    def __init__(self, source, rate=16000, channels=1, sample_width=DEFAULT_SAMPLE_WIDTH):
        self._source = source
        self.rate = int(rate)
        self.channels = int(channels)
        self.sample_width = int(sample_width)
        self._frame_bytes = max(1, self.channels * self.sample_width)
        self._closed = False

    def read(self, num_frames, exception_on_overflow=False):  # noqa: ARG002
        if self._closed or self._source.is_stopped:
            raise OSError("WebSocket audio stream đã đóng")
        return self._source._read_frames(int(num_frames), self.rate, self._frame_bytes)

    def get_read_available(self):
        if self._closed or self._source.is_stopped:
            return 0
        return self._source._available_bytes() // self._frame_bytes

    def stop_stream(self):
        self._closed = True

    def close(self):
        self._closed = True


class WsAudioSource:
    """WebSocket server chạy ở thread nền, cấp `WsAudioStream` cho `Recorder`."""

    def __init__(self, host="0.0.0.0", port=8766, path="/ws/audio", token="",
                 sample_rate=16000, channels=1, max_buffer_seconds=2.0,
                 read_timeout_s=0.5, e2ee_key="", e2ee_version=1,
                 max_consecutive_decrypt_errors=10):
        self.host = str(host)
        self.port = int(port)
        self.path = "/" + str(path or "/ws/audio").lstrip("/")
        self.token = str(token or "")
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.sample_width = DEFAULT_SAMPLE_WIDTH
        self._frame_bytes = max(1, self.channels * self.sample_width)
        self.max_buffer_bytes = max(
            self._frame_bytes * 512,
            int(float(max_buffer_seconds) * self.sample_rate * self._frame_bytes),
        )
        self.read_timeout_s = max(0.05, float(read_timeout_s))
        self.max_consecutive_decrypt_errors = max(1, int(max_consecutive_decrypt_errors))

        self._e2ee = None
        if e2ee_key:
            from voice.audio_e2ee import AudioE2ee
            self._e2ee = AudioE2ee(e2ee_key, version=e2ee_version)

        self._cond = threading.Condition()
        self._buf = bytearray()
        self._odd_byte = b""
        self._connected = False
        self._active_ws = None
        self._clients_seen = 0
        self._bytes_received = 0
        self._bytes_dropped = 0
        self._decrypt_errors = 0

        self.loop = None
        self._server = None
        self._thread = None
        self._started = threading.Event()
        self._stopped = threading.Event()
        self._start_error = None

    @property
    def is_connected(self) -> bool:
        with self._cond:
            return self._connected

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    @property
    def stats(self) -> dict:
        with self._cond:
            return {
                "connected": self._connected,
                "buffered_bytes": len(self._buf),
                "bytes_received": self._bytes_received,
                "bytes_dropped": self._bytes_dropped,
                "decrypt_errors": self._decrypt_errors,
                "e2ee_enabled": self._e2ee is not None,
                "clients_seen": self._clients_seen,
                "host": self.host,
                "port": self.port,
                "path": self.path,
            }

    # ------------------------- vòng đời server ------------------------- #

    def start(self, timeout=5.0) -> bool:
        """Khởi động WebSocket server ở thread nền. Ném lỗi nếu bind thất bại."""
        if self._thread is not None and self._thread.is_alive():
            return True
        try:
            from websockets.asyncio.server import serve  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "Thiếu gói 'websockets' để nhận audio từ ESP32 (pip install websockets)."
            ) from exc

        self._started.clear()
        self._stopped.clear()
        self._start_error = None
        self._thread = threading.Thread(
            target=self._run, name="ws-audio-source", daemon=True
        )
        self._thread.start()
        if not self._started.wait(timeout=timeout):
            raise RuntimeError(f"Quá thời gian khởi động WebSocket audio trên {self.host}:{self.port}")
        if self._start_error is not None:
            raise self._start_error
        return True

    def stop(self, timeout=1.5) -> bool:
        """Đóng server, đánh thức mọi reader đang chờ và dừng worker thread."""
        with self._cond:
            self._stopped.set()
            self._connected = False
            self._cond.notify_all()

        if self.loop is None or self.loop.is_closed():
            return True

        deadline = time.monotonic() + max(0.1, float(timeout))
        if self._server is not None and self.loop.is_running():
            async def _close():
                ws = self._active_ws
                if ws is not None:
                    try:
                        await ws.close(code=1001, reason="server_shutdown")
                    except Exception:
                        pass
                self._server.close()
                await self._server.wait_closed()

            coro = _close()
            try:
                wait_s = max(0.05, min(float(timeout), deadline - time.monotonic()))
                asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=wait_s)
            except Exception as exc:
                coro.close()
                logger.debug("Lỗi nhẹ khi đóng WebSocket audio server: %s", exc)

        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except RuntimeError:
            pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return not (self._thread is not None and self._thread.is_alive())

    def terminate(self):
        """Tương thích PyAudio.terminate() — được Recorder.close() gọi tự động."""
        self.stop()

    def open(self, format=None, channels=None, rate=None, input=True,  # noqa: A002, ARG002
             frames_per_buffer=1024):  # noqa: ARG002
        """Tương thích PyAudio.open() — tự khởi động server nếu chưa chạy."""
        if self._thread is None or not self._thread.is_alive():
            if not self._stopped.is_set():
                self.start()
        return WsAudioStream(
            self,
            rate=rate or self.sample_rate,
            channels=channels or self.channels,
            sample_width=self.sample_width,
        )

    # ------------------------- asyncio loop & handler ------------------------- #

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._start_server())
            self._started.set()
            self.loop.run_forever()
        except Exception as exc:
            self._start_error = exc
            logger.error("WebSocket audio server lỗi: %s", exc)
            self._started.set()
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.close()
            with self._cond:
                self._stopped.set()
                self._connected = False
                self._cond.notify_all()

    async def _start_server(self):
        from websockets.asyncio.server import serve

        self._server = await serve(
            self._handler,
            self.host,
            self.port,
            max_size=1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
        )
        # Nếu port=0 (OS tự cấp), cập nhật lại port thực tế để log và test đọc được.
        if self._server.sockets:
            self.port = int(self._server.sockets[0].getsockname()[1])
        logger.info(
            "WebSocket audio lắng nghe tại ws://%s:%d%s (PCM 16-bit, %d Hz, %d ch, e2ee=%s)",
            self.host, self.port, self.path, self.sample_rate, self.channels,
            f"AES-256-GCM/v{self._e2ee.version}" if self._e2ee else "off",
        )

    async def _handler(self, ws):
        path, token = _extract_path_and_token(ws)
        if path != self.path:
            logger.warning("Từ chối kết nối WS audio sai đường dẫn: %s", path)
            await ws.close(code=1008, reason="invalid_path")
            return
        if self.token and not hmac.compare_digest(token, self.token):
            logger.warning("Từ chối kết nối WS audio sai token từ %s", getattr(ws, "remote_address", "?"))
            await ws.close(code=1008, reason="unauthorized")
            return

        # Thay thế kết nối cũ nếu ESP32 reboot/reconnect mà socket cũ chưa kịp đóng.
        previous = self._active_ws
        self._active_ws = ws
        if previous is not None and previous is not ws:
            try:
                await previous.close(code=1001, reason="replaced_by_new_client")
            except Exception:
                pass

        with self._cond:
            self._buf.clear()
            self._odd_byte = b""
            self._connected = True
            self._clients_seen += 1
            self._cond.notify_all()

        remote = getattr(ws, "remote_address", "?")
        logger.info("ESP32 audio đã kết nối từ %s", remote)
        consecutive_decrypt_errors = 0
        try:
            async for message in ws:
                if isinstance(message, (bytes, bytearray)):
                    if not message:
                        continue
                    payload = bytes(message)
                    if self._e2ee is not None:
                        try:
                            payload = self._e2ee.decrypt(payload)
                            consecutive_decrypt_errors = 0
                        except Exception as exc:
                            consecutive_decrypt_errors += 1
                            with self._cond:
                                self._decrypt_errors += 1
                            if consecutive_decrypt_errors <= 3:
                                logger.warning("Giải mã gói audio ESP32 thất bại (%s): %s", remote, exc)
                            if consecutive_decrypt_errors >= self.max_consecutive_decrypt_errors:
                                logger.error(
                                    "Đóng kết nối ESP32 (%s) do %d gói giải mã AES-GCM lỗi liên tiếp.",
                                    remote, consecutive_decrypt_errors,
                                )
                                await ws.close(code=1008, reason="e2ee_decrypt_failed")
                                break
                            continue
                    if payload:
                        self._push_pcm(payload)
                else:
                    logger.debug("Bỏ qua gói text từ ESP32 audio: %s", str(message)[:120])
        except Exception as exc:
            logger.debug("Kết nối ESP32 audio kết thúc (%s): %s", remote, exc)
        finally:
            if self._active_ws is ws:
                self._active_ws = None
                with self._cond:
                    self._connected = False
                    self._cond.notify_all()
                logger.info("ESP32 audio đã ngắt kết nối (%s)", remote)

    # ------------------------- ring buffer (thread-safe) ------------------------- #

    def _push_pcm(self, chunk: bytes):
        with self._cond:
            if self._odd_byte:
                chunk = self._odd_byte + chunk
                self._odd_byte = b""
            rem = len(chunk) % self._frame_bytes
            if rem:
                self._odd_byte = chunk[-rem:]
                chunk = chunk[:-rem]
            if not chunk:
                return
            self._buf.extend(chunk)
            self._bytes_received += len(chunk)
            if len(self._buf) > self.max_buffer_bytes:
                overflow = len(self._buf) - self.max_buffer_bytes
                # Cắt theo bội số frame_bytes để luôn giữ căn chỉnh mẫu int16.
                overflow = ((overflow + self._frame_bytes - 1) // self._frame_bytes) * self._frame_bytes
                del self._buf[:overflow]
                self._bytes_dropped += overflow
            self._cond.notify_all()

    def _available_bytes(self) -> int:
        with self._cond:
            return len(self._buf)

    def _read_frames(self, num_frames: int, rate: int, frame_bytes: int) -> bytes:
        need = max(1, num_frames) * frame_bytes
        chunk_s = max(0.005, num_frames / max(1, rate))
        with self._cond:
            wait_budget = self.read_timeout_s if self._connected else chunk_s
            deadline = time.monotonic() + wait_budget
            while len(self._buf) < need and not self._stopped.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # Nếu đang offline mà ESP32 vừa kết nối, mở rộng budget để chờ gói đầu.
                was_connected = self._connected
                self._cond.wait(timeout=remaining)
                if not was_connected and self._connected and len(self._buf) < need:
                    deadline = time.monotonic() + self.read_timeout_s

            if self._stopped.is_set():
                raise OSError("WebSocket audio server đã dừng")
            if len(self._buf) >= need:
                data = bytes(self._buf[:need])
                del self._buf[:need]
                return data
            if self._buf:
                # Trả phần còn lại đệm thêm 0 nếu thiếu cuối lượt để không mất dữ liệu.
                data = bytes(self._buf) + (b"\x00" * (need - len(self._buf)))
                self._buf.clear()
                return data
            return b"\x00" * need
