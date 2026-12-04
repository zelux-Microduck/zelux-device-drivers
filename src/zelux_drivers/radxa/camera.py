"""V4L2/libcamera 摄像头适配器。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


class RadxaCamera:
    def __init__(self, ctx, device: str | None = None, stream_port: int = 8443) -> None:
        self.ctx = ctx
        self.device = device
        self.stream_port = stream_port
        self.last_error = ''
        self._lock = asyncio.Lock()
        self._detected_device = None
        self._capabilities = {}
        self._preview_cleanup = None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        await self.wait_preview_closed()

    async def wait_preview_closed(self) -> None:
        if self._preview_cleanup:
            await asyncio.shield(self._preview_cleanup)

    def info(self) -> dict:
        # Opening/closing a VIN node during capture can reset its pipeline.
        dev = self.device or self._detected_device
        if dev is None and not self._lock.locked():
            dev = self._video_device()
            self._detected_device = dev
        tools = [name for name in ('ffmpeg', 'rpicam-still', 'libcamera-still') if shutil.which(name)]
        return {"driver": "v4l2-libcamera", "device": dev,
                "available": bool(tools) and bool(dev or any(t != 'ffmpeg' for t in tools)),
                "tools": tools, "last_error": self.last_error,
                "verified": False if self.last_error else None}

    async def snapshot(self, path: str) -> bool:
        # HTTP disconnect and child shutdown are asynchronous. Do not probe or
        # reopen the vendor node until cleanup has really relinquished ownership.
        try:
            await asyncio.wait_for(self._lock.acquire(), 5)
        except asyncio.TimeoutError:
            self.last_error = 'Camera busy; stop preview and wait for capture to close'
            return False
        try:
            return await self._snapshot(path)
        except Exception as exc:
            self.last_error = f'{type(exc).__name__}: {exc}'
            return False
        finally:
            self._lock.release()

    def _capture_capabilities(self, device):
        # A failed QUERYCAP (e.g. EBUSY) is not evidence of a generic V4L2
        # camera. Reopening/closing a VIN node may itself reset its pipeline.
        if device not in self._capabilities:
            value = self._device_capabilities(Path(device))
            if not value[0]:
                raise RuntimeError('Cannot identify camera driver; device may still be busy')
            self._capabilities[device] = value
        return self._capabilities[device]

    async def preview_frames(self):
        """One bounded, isolated capture/encoder pair; disconnect releases hardware."""
        from .camera_stream import preview_frames
        from contextlib import aclosing
        async with aclosing(preview_frames(self)) as frames:
            async for frame in frames:
                yield frame

    async def _snapshot(self, path: str) -> bool:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Capture into a private temporary directory; never report stale files as success.
        with tempfile.TemporaryDirectory(prefix='.camera-', dir=target.parent) as directory:
            output = Path(directory) / target.name
            return await self._capture(output, target)

    async def _capture(self, output: Path, target: Path) -> bool:
        dev = self.device or self._detected_device or self._video_device()
        self._detected_device = dev
        commands = []
        if dev and shutil.which("ffmpeg"):
            driver, _ = self._capture_capabilities(dev)
            if driver == 'sunxi-vin':
                raw = output.with_suffix('.nv12')
                commands.append([
                    [sys.executable, str(Path(__file__).with_name('sunxi_capture.py')),
                     '--device', dev, '--output', str(raw)],
                    ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'rawvideo',
                     '-pixel_format', 'nv12', '-video_size', '640x480', '-i', str(raw),
                     '-frames:v', '1', '-y', str(output)]])
            else:
                commands.append([["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "v4l2",
                                  "-i", dev, "-frames:v", "1", "-y", str(output)]])
        # A named V4L2 device must not silently fall back to a different camera.
        if not self.device:
            for tool in ('rpicam-still', 'libcamera-still'):
                if shutil.which(tool):
                    commands.append([[tool, '-n', '-t', '1000', '--width', '1280',
                                      '--height', '720', '--encoding', 'png', '-o', str(output)]])
        errors = []
        for pipeline in commands:
            command = pipeline[0]
            try:
                output.unlink(missing_ok=True)
                for command in pipeline:
                    await self._run(command)
                if output.is_file() and output.stat().st_size:
                    # Agent's image contract is PNG, not a differently named JPEG.
                    with output.open('rb') as image:
                        signature = image.read(8)
                    if target.suffix.lower() == '.png' and signature != b'\x89PNG\r\n\x1a\n':
                        errors.append(command[0] + ': output is not PNG')
                        continue
                    os.replace(output, target)
                    self.last_error = ''
                    return True
                errors.append(command[0] + ': no valid image')
            except Exception as exc:
                errors.append(command[0] + ': ' + type(exc).__name__ + ': ' + str(exc))
        self.last_error = '; '.join(errors)[-2048:] if errors else 'No capture tool/device: check CSI sensor, media pipeline and ffmpeg/libcamera installation'
        return False

    @staticmethod
    async def _run(command):
        # Files avoid pipe deadlock; native ISP runs only in the bounded worker.
        env = None
        if len(command) > 1 and command[1] == str(Path(__file__).with_name('sunxi_capture.py')):
            env = RadxaCamera._sunxi_environment()
        with tempfile.TemporaryFile() as stderr:
            proc = await asyncio.create_subprocess_exec(
                *command, stdout=subprocess.DEVNULL, stderr=stderr, env=env)
            try:
                await asyncio.wait_for(proc.wait(), timeout=8)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if proc.returncode:
                stderr.seek(0)
                raise RuntimeError(stderr.read(2048).decode(errors='replace').strip()
                                   or f'exit status {proc.returncode}')

    @staticmethod
    def _sunxi_environment(runtime: Path | None = None):
        runtime = runtime if runtime is not None else Path('/opt/zelux/camera/isp602/current')
        if not runtime.exists() and not runtime.is_symlink():
            return None  # Other installations continue to use their OS ISP.
        manifest = json.loads((runtime / 'manifest.json').read_text())
        if (manifest.get('schema') != 'zelux.camera-isp-build/v1'
                or manifest.get('isp_version') != 602
                or manifest.get('profile') != 'imx219_1080p_isp_cfg'):
            raise RuntimeError('Invalid IMX219 ISP runtime manifest')
        for name in ('libAWIspApi.so', 'libisp.so', 'libisp_ini.so'):
            digest = hashlib.sha256((runtime / name).read_bytes()).hexdigest()
            if manifest.get('libraries', {}).get(name) != digest:
                raise RuntimeError(f'IMX219 ISP runtime checksum mismatch: {name}')
        env = os.environ.copy()
        # Only the camera worker gets this search path, never Agent or FFmpeg.
        env['LD_LIBRARY_PATH'] = str(runtime.resolve())
        return env

    def stream_url(self) -> str | None:
        # No Agent streaming route exists yet; an unrelated open port is not a stream.
        return None

    @staticmethod
    def _video_device() -> str | None:
        return next((str(path) for path in sorted(Path('/dev').glob('video*'))
                     if RadxaCamera._capture_device(path)), None)

    @staticmethod
    def _capture_device(path: Path) -> bool:
        driver, caps = RadxaCamera._device_capabilities(path)
        return not bool(caps & (0x4000 | 0x8000)) and (
            bool(caps & 1) or (driver == 'sunxi-vin' and bool(caps & 0x1000)))

    @staticmethod
    def _device_capabilities(path: Path) -> tuple[str, int]:
        try:
            import fcntl
            capability = bytearray(104)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            try:
                fcntl.ioctl(fd, 0x80685600, capability, True)  # VIDIOC_QUERYCAP
            finally:
                os.close(fd)
            caps, device_caps = struct.unpack_from('II', capability, 84)
            if caps & 0x80000000:  # V4L2_CAP_DEVICE_CAPS
                caps = device_caps
            return bytes(capability[:16]).split(b'\0')[0].decode(errors='replace'), caps
        except (ImportError, OSError):
            return '', 0
