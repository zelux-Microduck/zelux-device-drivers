"""Demand-driven MJPEG preview, without restarting ISP for every frame."""
import asyncio
from contextlib import aclosing
from pathlib import Path
import shutil
import sys


async def jpeg_frames(reader):
    data = bytearray()
    while True:
        chunk = await asyncio.wait_for(reader.read(65536), 8)
        if not chunk:
            raise RuntimeError('Camera encoder stopped')
        data.extend(chunk)
        if len(data) > 2 * 1024 * 1024:
            raise RuntimeError('Camera frame exceeds preview limit')
        while True:
            end = data.find(b'\xff\xd9')
            if end < 0:
                break
            frame = bytes(data[:end + 2])
            del data[:end + 2]
            if not frame.startswith(b'\xff\xd8'):
                raise RuntimeError('Invalid camera JPEG frame')
            yield frame


async def stop_process(process):
    if process is None:
        return

    async def drain():
        reader = getattr(process, 'stdout', None)
        if reader:
            while await reader.read(65536):
                pass

    # asyncio subprocess.wait() can remain blocked after exit if a full stdout
    # pipe has paused its transport. Keep draining while terminating/reaping.
    draining = asyncio.create_task(drain())
    try:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), 2)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(process.wait(), 2)
    finally:
        draining.cancel()
        await asyncio.gather(draining, return_exceptions=True)


async def preview_frames(camera):
    if camera._preview_cleanup and not camera._preview_cleanup.done():
        await asyncio.wait_for(asyncio.shield(camera._preview_cleanup), 5)
    if camera._lock.locked():
        raise RuntimeError('Camera busy; another preview or snapshot is active')
    await camera._lock.acquire()
    worker = encoder = pump = None
    try:
        device = camera._video_device()
        if not device or not shutil.which('ffmpeg'):
            raise RuntimeError('Camera device or FFmpeg unavailable')
        if camera._capture_capabilities(device)[0] == 'sunxi-vin':
            worker = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name('sunxi_capture.py')),
                '--device', device, '--stream', '--fps', '10',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env=camera._sunxi_environment())
            source = ['-probesize', '32', '-analyzeduration', '0', '-f', 'rawvideo',
                      '-pixel_format', 'nv12', '-video_size', '640x480', '-framerate', '10', '-i', 'pipe:0']
            filters = []
        else:
            # Let the webcam negotiate its input mode. Bound the preview rate
            # and frame dimensions independently of the modes it can capture.
            source = ['-f', 'v4l2', '-i', device]
            filters = ['-vf', 'fps=10,scale=w=min(640\\,iw):h=min(480\\,ih):force_original_aspect_ratio=decrease']
        encoder = await asyncio.create_subprocess_exec(
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-threads', '1',
            *source, *filters, '-an', '-c:v', 'mjpeg', '-threads', '1',
            '-q:v', '5', '-f', 'image2pipe', 'pipe:1',
            stdin=asyncio.subprocess.PIPE if worker else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        if worker:
            async def transfer():
                try:
                    while chunk := await worker.stdout.read(65536):
                        encoder.stdin.write(chunk)
                        await encoder.stdin.drain()
                finally:
                    encoder.stdin.close()

            pump = asyncio.create_task(transfer())
        async with aclosing(jpeg_frames(encoder.stdout)) as frames:
            async for frame in frames:
                camera.last_error = ''
                yield frame
    except Exception as exc:
        camera.last_error = str(exc)
        raise
    finally:
        async def cleanup():
            try:
                if pump:
                    pump.cancel()
                    await asyncio.gather(pump, return_exceptions=True)
                # Reap both even if one fails; keep ownership until both exit.
                results = await asyncio.gather(stop_process(worker), stop_process(encoder),
                                               return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            finally:
                camera._lock.release()

        # Starlette/AnyIO cancels the response's entire task scope on disconnect.
        # Cleanup must outlive that cancellation, and retain the device lock.
        camera._preview_cleanup = asyncio.create_task(cleanup())
        await asyncio.shield(camera._preview_cleanup)
