import asyncio
import sys
from unittest.mock import patch

import pytest

from zelux_drivers.radxa.camera import RadxaCamera
from zelux_drivers.radxa.camera_stream import jpeg_frames, stop_process


def test_jpeg_chunk_boundaries_and_multiple_frames():
    async def check():
        reader = asyncio.StreamReader()
        reader.feed_data(b'\xff\xd8first\xff')
        frames = jpeg_frames(reader)
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(0)
        reader.feed_data(b'\xd9\xff\xd8second\xff\xd9')
        assert await pending == b'\xff\xd8first\xff\xd9'
        assert await anext(frames) == b'\xff\xd8second\xff\xd9'
        await frames.aclose()
    asyncio.run(check())


@pytest.mark.parametrize('data, message', [(b'', 'stopped'),
                         (b'invalid\xff\xd9', 'Invalid'),
                         (b'x' * (2 * 1024 * 1024 + 1), 'exceeds')])
def test_invalid_or_unbounded_encoder_output_fails(data, message):
    async def check():
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        with pytest.raises(RuntimeError, match=message):
            await anext(jpeg_frames(reader))
    asyncio.run(check())


def test_preview_close_reaps_both_processes_and_releases_camera():
    class Input:
        def write(self, data):
            pass
        async def drain(self):
            pass
        def close(self):
            pass

    class Process:
        def __init__(self, data):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data(data)
            self.stdin = Input()
            self.returncode = None
            self.terminated = False
        def terminate(self):
            self.terminated = True
            self.returncode = 0
        async def wait(self):
            return self.returncode

    async def check():
        camera = RadxaCamera(None, device='/dev/video0')
        worker, encoder = Process(b'raw'), Process(b'\xff\xd8frame\xff\xd9')
        calls = []
        async def spawn(*args, **kwargs):
            calls.append((args, kwargs))
            return worker if len(calls) == 1 else encoder
        with patch('shutil.which', return_value='ffmpeg'), \
             patch.object(camera, '_device_capabilities', return_value=('sunxi-vin', 0)), \
             patch.object(camera, '_sunxi_environment', return_value={'LD_LIBRARY_PATH': '/isolated'}), \
             patch('asyncio.create_subprocess_exec', side_effect=spawn):
            stream = camera.preview_frames()
            assert await anext(stream) == b'\xff\xd8frame\xff\xd9'
            assert camera._lock.locked()
            assert not await camera.snapshot('unused.png')
            other = camera.preview_frames()
            with pytest.raises(RuntimeError, match='busy'):
                await anext(other)
            await stream.aclose()
        assert worker.terminated and encoder.terminated
        assert not camera._lock.locked()
        assert '--stream' in calls[0][0]
        assert calls[0][1]['env'] == {'LD_LIBRARY_PATH': '/isolated'}
        assert 'env' not in calls[1][1]
    asyncio.run(check())


def test_process_that_ignores_terminate_is_killed_and_reaped():
    class Process:
        returncode = None
        killed = False
        def terminate(self):
            pass
        def kill(self):
            self.killed = True
        async def wait(self):
            if not self.killed:
                raise asyncio.TimeoutError
            self.returncode = -9
    process = Process()
    asyncio.run(stop_process(process))
    assert process.killed and process.returncode == -9


def test_cancelled_close_keeps_lock_until_reaped_then_snapshot_and_preview_work():
    async def check():
        camera = RadxaCamera(None, device='/dev/video0')
        closing_started = asyncio.Event()
        allow_exit = asyncio.Event()

        class Input:
            def write(self, data):
                pass
            async def drain(self):
                pass
            def close(self):
                pass

        class Process:
            def __init__(self, data):
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_data(data)
                self.stdin = Input()
                self.returncode = None
                self.reaped = False
            def terminate(self):
                closing_started.set()
            async def wait(self):
                await allow_exit.wait()
                self.returncode = 0
                self.reaped = True

        processes = []
        async def spawn(*args, **kwargs):
            process = Process(b'raw' if len(processes) % 2 == 0 else b'\xff\xd8frame\xff\xd9')
            processes.append(process)
            return process

        async def snapshot(path):
            assert all(p.reaped for p in processes)
            return True

        with patch('shutil.which', return_value='ffmpeg'), \
             patch.object(camera, '_device_capabilities', return_value=('sunxi-vin', 0x1000)), \
             patch.object(camera, '_sunxi_environment', return_value=None), \
             patch.object(camera, '_snapshot', side_effect=snapshot), \
             patch('asyncio.create_subprocess_exec', side_effect=spawn):
            stream = camera.preview_frames()
            await anext(stream)
            closing = asyncio.create_task(stream.aclose())
            await closing_started.wait()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            assert camera._lock.locked(), 'cancelled HTTP task must not release hardware early'
            shot = asyncio.create_task(camera.snapshot('unused.png'))
            await asyncio.sleep(0)
            assert not shot.done(), 'snapshot must wait for actual child shutdown'
            allow_exit.set()
            assert await shot
            await camera.wait_preview_closed()
            assert not camera._lock.locked()
            second = camera.preview_frames()
            assert await anext(second) == b'\xff\xd8frame\xff\xd9'
            await second.aclose()
            assert all(p.reaped for p in processes)
    asyncio.run(check())


def test_real_child_with_full_stdout_pipe_can_be_reaped():
    async def check():
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-c', "import os; os.write(1, b'x' * 1048576)",
            stdout=asyncio.subprocess.PIPE, limit=1024)
        try:
            for _ in range(100):
                if process.stdout._paused:
                    break
                await asyncio.sleep(0.01)
            assert process.stdout._paused, 'fixture must fill the unread pipe'
            await asyncio.wait_for(stop_process(process), 5)
            assert process.returncode is not None
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()
    asyncio.run(check())
