import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from zelux_drivers.radxa.camera import RadxaCamera


PNG = b'\x89PNG\r\n\x1a\nfixture'


def test_libcamera_writes_requested_png_path(tmp_path):
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        Path(args[-1]).write_bytes(PNG)
        async def wait():
            return 0
        return SimpleNamespace(returncode=0, wait=wait)
    camera = RadxaCamera(None)
    with patch.object(camera, '_video_device', return_value=None), \
         patch('shutil.which', side_effect=lambda name: name if name == 'libcamera-still' else None), \
         patch('asyncio.create_subprocess_exec', side_effect=spawn):
        assert not camera.info()['available']
        assert camera.info()['snapshot_available']
        assert not camera.info()['preview_available']
        path = tmp_path / 'shot.png'
        assert asyncio.run(camera.snapshot(str(path)))
        assert camera.info()['available']
        assert path.read_bytes() == PNG
        assert '--encoding' in calls[0] and 'png' in calls[0]
        assert not camera.last_error


def test_missing_tools_and_stale_target_do_not_report_success(tmp_path):
    path = tmp_path / 'shot.png'
    path.write_bytes(PNG)
    camera = RadxaCamera(None)
    with patch.object(camera, '_video_device', return_value=None), patch('shutil.which', return_value=None):
        assert not asyncio.run(camera.snapshot(str(path)))
    assert path.read_bytes() == PNG
    assert camera.last_error
    assert camera.stream_url() is None


def test_timeout_kills_and_reaps_child(tmp_path):
    camera = RadxaCamera(None, device='/dev/video9')
    class Process:
        returncode = None
        killed = False
        reaped = False
        async def wait(self):
            if self.killed:
                self.reaped = True
                self.returncode = -9
                return -9
            raise asyncio.TimeoutError()
        def kill(self):
            self.killed = True
    process = Process()
    async def spawn(*args, **kwargs):
        return process
    with patch.object(camera, '_device_capabilities', return_value=('uvcvideo', 1)), \
         patch('shutil.which', return_value='ffmpeg'), patch('asyncio.create_subprocess_exec', side_effect=spawn):
        assert not asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
    assert process.killed and process.reaped
    assert 'TimeoutError' in camera.last_error


def test_rejects_jpeg_masquerading_as_png(tmp_path):
    camera = RadxaCamera(None, device='/dev/video9')
    async def spawn(*args, **kwargs):
        Path(args[-1]).write_bytes(b'JPEG')
        async def wait():
            return 0
        return SimpleNamespace(returncode=0, wait=wait)
    with patch.object(camera, '_device_capabilities', return_value=('uvcvideo', 1)), \
         patch('shutil.which', return_value='ffmpeg'), patch('asyncio.create_subprocess_exec', side_effect=spawn):
        assert not asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
    assert not (tmp_path / 'shot.png').exists()
    assert 'not PNG' in camera.last_error


def test_allwinner_runs_isolated_worker_then_nv12_conversion(tmp_path):
    camera = RadxaCamera(None, device='/dev/video0')
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        if '--output' in args:
            Path(args[-1]).write_bytes(b'raw frame')
        else:
            Path(args[-1]).write_bytes(PNG)
        async def wait():
            return 0
        return SimpleNamespace(returncode=0, wait=wait)
    with patch.object(camera, '_device_capabilities', return_value=('sunxi-vin', 0x1000)), \
         patch('shutil.which', return_value='ffmpeg'), \
         patch('asyncio.create_subprocess_exec', side_effect=spawn):
        assert asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
    assert len(calls) == 2
    assert calls[0][1].endswith('sunxi_capture.py')
    assert calls[1][calls[1].index('-f') + 1] == 'rawvideo'
    assert not list(tmp_path.glob('.camera-*'))


def test_allwinner_worker_failure_never_converts_stale_raw(tmp_path):
    camera = RadxaCamera(None, device='/dev/video0')
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        async def wait():
            return 1
        return SimpleNamespace(returncode=1, wait=wait)
    with patch.object(camera, '_device_capabilities', return_value=('sunxi-vin', 0x1000)), \
         patch('shutil.which', return_value='ffmpeg'), \
         patch('asyncio.create_subprocess_exec', side_effect=spawn):
        assert not asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
    assert len(calls) == 1
    assert camera.last_error


def test_multiplane_only_accepted_for_supported_capture_backend():
    import pytest
    for driver, caps, expected in [('sunxi-vin', 0x1000, True), ('uvcvideo', 1, True),
                                   ('codec', 0x1000, False), ('sunxi-vin', 0x9000, False)]:
        camera = RadxaCamera(None, device='/dev/video0')
        with patch.object(camera, '_device_capabilities', return_value=(driver, caps)):
            if expected:
                assert camera._video_device() == camera.device
            else:
                with pytest.raises(RuntimeError, match='capture node'):
                    camera._video_device()


def test_status_does_not_reopen_vendor_node_while_capturing():
    camera = RadxaCamera(None)
    async def check():
        async with camera._lock:
            with patch.object(camera, '_video_device') as probe:
                camera.info()
                probe.assert_not_called()
    asyncio.run(check())


def test_isp_runtime_is_verified_and_scoped_to_worker_environment(tmp_path):
    libraries = {}
    for name in ('libAWIspApi.so', 'libisp.so', 'libisp_ini.so'):
        (tmp_path / name).write_bytes(name.encode())
        libraries[name] = hashlib.sha256(name.encode()).hexdigest()
    (tmp_path / 'manifest.json').write_text(json.dumps({
        'schema': 'zelux.camera-isp-build/v1', 'isp_version': 602,
        'profile': 'imx219_1080p_isp_cfg', 'libraries': libraries}))
    with patch.dict('os.environ', {'LD_LIBRARY_PATH': '/original'}):
        env = RadxaCamera._sunxi_environment(tmp_path)
        assert env['LD_LIBRARY_PATH'] == str(tmp_path.resolve())
        import os
        assert os.environ['LD_LIBRARY_PATH'] == '/original'
    (tmp_path / 'libisp.so').write_bytes(b'changed runtime')
    import pytest
    with pytest.raises(RuntimeError, match='checksum mismatch'):
        RadxaCamera._sunxi_environment(tmp_path)


def test_missing_optional_isp_runtime_preserves_os_path(tmp_path):
    assert RadxaCamera._sunxi_environment(tmp_path / 'not-installed') is None


def test_failed_probe_never_falls_back_to_generic_ffmpeg(tmp_path):
    camera = RadxaCamera(None, device='/dev/video0')
    with patch.object(camera, '_device_capabilities', return_value=('', 0)), \
         patch('shutil.which', return_value='ffmpeg'), \
         patch('asyncio.create_subprocess_exec') as spawn:
        assert not asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
    spawn.assert_not_called()
    assert 'Cannot identify camera driver' in camera.last_error


def test_successful_driver_probe_is_cached_not_reopened():
    camera = RadxaCamera(None, device='/dev/video0')
    with patch.object(camera, '_device_capabilities', return_value=('sunxi-vin', 0x1000)) as probe:
        assert camera._capture_capabilities('/dev/video0')[0] == 'sunxi-vin'
        probe.side_effect = AssertionError('must not reopen cached VIN node')
        assert camera._capture_capabilities('/dev/video0')[0] == 'sunxi-vin'
        assert probe.call_count == 1


def test_explicit_noncapture_node_never_uses_other_cameras(tmp_path):
    import pytest
    ctx = SimpleNamespace(config=SimpleNamespace(camera_device='/dev/video2'))
    camera = RadxaCamera(ctx)
    assert camera.device == '/dev/video2'
    assert RadxaCamera(ctx, device='/dev/video9').device == '/dev/video9'
    with patch.object(camera, '_device_capabilities', return_value=('codec', 0x4000)), \
         patch('shutil.which', side_effect=lambda name: name), \
         patch('asyncio.create_subprocess_exec') as spawn:
        status = camera.info()
        assert not status['available'] and not status['snapshot_available'] and not status['preview_available']
        assert status['device'] == camera.device
        assert not asyncio.run(camera.snapshot(str(tmp_path / 'shot.png')))
        with pytest.raises(RuntimeError, match='capture node'):
            asyncio.run(anext(camera.preview_frames()))
        spawn.assert_not_called()


def test_libcamera_cli_cannot_use_explicit_v4l2_without_ffmpeg():
    camera = RadxaCamera(None, device='/dev/video0')
    with patch.object(camera, '_device_capabilities', return_value=('uvcvideo', 1)), \
         patch('shutil.which', side_effect=lambda name: name if name == 'libcamera-still' else None):
        state = camera.info()
    assert not state['available'] and not state['snapshot_available'] and not state['preview_available']


def test_auto_selection_rediscovered_after_node_replaced(tmp_path):
    first, second = tmp_path / 'video0', tmp_path / 'video2'
    first.touch()
    second.touch()
    camera = RadxaCamera(None)
    capabilities = {first: ('sunxi-vin', 0x1000), second: ('uvcvideo', 1)}
    with patch.object(Path, 'glob', return_value=[first, second]), \
         patch.object(camera, '_device_capabilities', side_effect=capabilities.get) as probe:
        assert camera._video_device() == str(first)
        assert camera._video_device() == str(first)
        assert probe.call_count == 1
        original = first.with_suffix('.unplugged')
        first.rename(original)
        first.touch()
        capabilities[first] = ('codec', 0x8000)
        assert camera._video_device() == str(second)
        assert camera._capture_capabilities(str(second)) == ('uvcvideo', 1)
        assert probe.call_count == 3


def test_configured_camera_selects_second_node_without_probing_the_first(tmp_path):
    usb, csi = tmp_path / 'video0', tmp_path / 'video4'
    usb.touch()
    csi.touch()
    capabilities = {usb: ('uvcvideo', 1), csi: ('sunxi-vin', 0x1000)}
    with patch.object(Path, 'glob', return_value=[csi, usb]), \
         patch.object(RadxaCamera, '_device_capabilities', side_effect=capabilities.get) as probe:
        assert RadxaCamera(None)._video_device() == str(usb)
        probe.assert_called_once_with(usb)
        probe.reset_mock()
        configured = RadxaCamera(SimpleNamespace(config=SimpleNamespace(camera_device=str(csi))))
        assert configured._video_device() == str(csi)
        probe.assert_called_once_with(csi)
