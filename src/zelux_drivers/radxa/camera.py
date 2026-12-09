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
        configured_device = getattr(getattr(ctx, 'config', None), 'camera_device', None)
        self.device = configured_device if device is None else device
        self.stream_port = stream_port
        self.last_error = ''
        self._lock = asyncio.Lock()
        self._detected_device = None
        self._node_identity = None
        self._node_caps = None
        self._libcamera_verified = False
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
        dev = self._detected_device
        error = self.last_error
        if not self._lock.locked():
            try:
                dev = self._video_device()
            except RuntimeError as exc:
                dev, error = None, str(exc)
        tools = [name for name in ('ffmpeg', 'rpicam-still', 'libcamera-still') if shutil.which(name)]
        v4l2 = dev is not None and 'ffmpeg' in tools
        libcamera = not self.device and any(t != 'ffmpeg' for t in tools)
        return {"driver": "v4l2-libcamera", "device": self.device or dev,
                "available": v4l2 or (libcamera and self._libcamera_verified),
                "snapshot_available": v4l2 or libcamera, "preview_available": v4l2,
                "tools": tools, "last_error": error, "verified": False if error else None}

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
        path = Path(device)
        try:
            stat = path.stat()
            identity = (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
        except OSError:
            identity = None
        if self._detected_device == device and self._node_identity == identity:
            return self._node_caps
        driver, caps = self._device_capabilities(path)
        if not driver:
            raise RuntimeError(f'Cannot identify camera driver at {device}; device may be absent or busy')
        if caps & (0x4000 | 0x8000) or not (caps & 1 or (driver == 'sunxi-vin' and caps & 0x1000)):
            raise RuntimeError(f'{device} is not a supported V4L2 capture node')
        self._detected_device, self._node_identity = device, identity
        self._node_caps = (driver, caps)
        return self._node_caps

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
        self._libcamera_verified = False
        dev = self._video_device()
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
                    self._libcamera_verified = command[0] in ('rpicam-still', 'libcamera-still')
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
        # Local preview uses preview_frames(); this driver has no external stream URL.
        return None

    def _video_device(self) -> str | None:
        first = self.device or self._detected_device
        if first:
            try:
                self._capture_capabilities(first)
                return first
            except RuntimeError:
                self._detected_device = None
                if self.device:
                    raise
        for path in sorted(Path('/dev').glob('video*')):
            device = str(path)
            if device == first:
                continue
            try:
                self._capture_capabilities(device)
                return device
            except RuntimeError:
                continue
        return None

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
