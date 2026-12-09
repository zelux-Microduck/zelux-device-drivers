"""Isolated Allwinner VIN snapshot worker (Linux ARM64 vendor kernel).

Keep the capture fd open while initializing ISP 3A: closing it between input,
format and capture resets the vendor media pipeline. Run only as a subprocess,
so native library faults cannot take down the Agent.
"""
from __future__ import annotations

import argparse
import ctypes as C
import mmap
import os
from pathlib import Path
import select
import struct
import sys
import time


class Isp:
    """AWIspApi ABI shipped by the board OS; do not bundle vendor binaries."""

    def __init__(self):
        noargs = C.CFUNCTYPE(C.c_int)
        one = C.CFUNCTYPE(C.c_int, C.c_int)
        region = C.CFUNCTYPE(C.c_int, *([C.c_int] * 5))
        two = C.CFUNCTYPE(C.c_int, C.c_int, C.c_int)

        class Api(C.Structure):
            _fields_ = [('init', noargs), ('af_region', region), ('scene', two),
                        ('ae_region', region), ('get_id', one), ('start', one),
                        ('large_image', one), ('stop', one), ('wait', one),
                        ('uninit', noargs)]

        self.lib = C.CDLL('libAWIspApi.so')
        self.lib.CreateAWIspApi.restype = C.POINTER(Api)
        self.lib.DestroyAWIspApi.argtypes = [C.POINTER(Api)]
        self.pointer = self.lib.CreateAWIspApi()
        self.initialized = False
        self.started = False
        self.isp_id = -1
        if not self.pointer:
            raise RuntimeError('CreateAWIspApi failed')

    def start(self, video_id):
        api = self.pointer.contents
        if api.init() < 0:
            raise RuntimeError('ISP API initialization failed')
        self.initialized = True
        self.isp_id = api.get_id(video_id)
        if self.isp_id < 0 or api.start(self.isp_id) < 0:
            raise RuntimeError('ISP 3A start failed')
        self.started = True

    def close(self):
        if self.pointer:
            api = self.pointer.contents
            if self.started:
                api.stop(self.isp_id)
                api.wait(self.isp_id)
            if self.initialized:
                api.uninit()
            self.lib.DestroyAWIspApi(self.pointer)
            self.pointer = None


def capture(device: str, output: Path | None, frames: int = 45, fps: int = 10) -> None:
    import fcntl

    if C.sizeof(C.c_void_p) != 8:
        raise RuntimeError('Allwinner snapshot worker requires a 64-bit OS')

    def ioctl(number, data, write_only=False):
        request = ((1 if write_only else 3) << 30) | (len(data) << 16) | (ord('V') << 8) | number
        fcntl.ioctl(fd, request, data, True)

    fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
    mappings = []
    isp = None
    streaming = False
    try:
        # A second process must not change this pipeline during a capture.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        capability = bytearray(104)
        fcntl.ioctl(fd, 0x80685600, capability, True)
        if bytes(capability[:16]).split(b'\0')[0] != b'sunxi-vin':
            raise RuntimeError('Not a sunxi-vin capture device')
        ioctl(39, bytearray(struct.pack('I', 0)))  # S_INPUT
        parameters = bytearray(204)
        struct.pack_into('I', parameters, 0, 9)  # CAPTURE_MPLANE
        struct.pack_into('III', parameters, 8, 2, 1, 30)  # video mode, 30 fps
        ioctl(22, parameters)
        fmt = bytearray(208)
        struct.pack_into('I', fmt, 0, 9)
        struct.pack_into('IIII', fmt, 8, 640, 480, int.from_bytes(b'NV12', 'little'), 1)
        ioctl(5, fmt)
        width, height, fourcc = struct.unpack_from('III', fmt, 8)
        if (width, height, fourcc, fmt[188]) != (640, 480, int.from_bytes(b'NV12', 'little'), 1):
            raise RuntimeError('Unexpected negotiated camera format; refusing misdecoded image')

        request = bytearray(20)
        struct.pack_into('III', request, 0, 3, 9, 1)  # MMAP
        ioctl(8, request)
        count = struct.unpack_from('I', request)[0]
        if not 1 <= count <= 8:
            raise RuntimeError('Invalid capture buffer count')

        def buffer(index=0):
            plane = C.create_string_buffer(64)
            value = bytearray(88)
            struct.pack_into('II', value, 0, index, 9)
            struct.pack_into('I', value, 60, 1)
            struct.pack_into('Q', value, 64, C.addressof(plane))
            struct.pack_into('I', value, 72, 1)
            return value, plane

        for index in range(count):
            value, plane = buffer(index)
            ioctl(9, value)
            length = struct.unpack_from('I', plane, 4)[0]
            offset = struct.unpack_from('I', plane, 8)[0]
            if length < 640 * 480 * 3 // 2 or length > 16 * 1024 * 1024:
                raise RuntimeError('Invalid camera buffer size')
            mappings.append(mmap.mmap(fd, length, mmap.MAP_SHARED,
                                      mmap.PROT_READ | mmap.PROT_WRITE, offset=offset))
            ioctl(15, value)

        isp = Isp()
        # A configured /dev/v4l/by-path alias can point to any videoN. Match
        # the ISP to the device we actually opened, including after hotplug.
        node = Path(f'/proc/self/fd/{fd}').resolve(strict=True)
        isp.start(int(node.name.removeprefix('video')))
        ioctl(18, bytearray(struct.pack('I', 9)), write_only=True)
        streaming = True
        deadline = time.monotonic() + 5
        frame = 0
        next_output = 0.0
        while output is None or frame < frames:
            if output is None:
                deadline = time.monotonic() + 5
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise TimeoutError('Camera frame timeout')
            value, plane = buffer()
            ioctl(17, value)
            index = struct.unpack_from('I', value)[0]
            used = struct.unpack_from('I', plane)[0]
            offset = struct.unpack_from('I', plane, 16)[0]
            if index >= len(mappings) or used - offset != 640 * 480 * 3 // 2:
                raise RuntimeError('Unexpected NV12 frame layout')
            if output is None and frame >= frames and time.monotonic() >= next_output:
                sys.stdout.buffer.write(mappings[index][offset:used])
                sys.stdout.buffer.flush()
                next_output = time.monotonic() + 1 / fps
            elif output is not None and frame == frames - 1:
                output.write_bytes(mappings[index][offset:used])
            ioctl(15, value)
            frame += 1
    finally:
        try:
            if streaming:
                ioctl(19, bytearray(struct.pack('I', 9)), write_only=True)
        finally:
            try:
                if isp:
                    isp.close()
            finally:
                for mapping in mappings:
                    mapping.close()
                os.close(fd)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--device', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path)
    mode.add_argument('--stream', action='store_true')
    parser.add_argument('--fps', type=int, choices=range(1, 16), default=10)
    args = parser.parse_args()
    if args.stream:
        # Vendor C libraries print to fd 1. Keep those messages out of raw video.
        raw_fd = os.dup(1)
        os.dup2(2, 1)
        sys.stdout = os.fdopen(raw_fd, 'w', buffering=1)
        import signal
        def terminate(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, terminate)
    try:
        capture(args.device, args.output, fps=args.fps)
    except Exception as error:
        print(f'Allwinner camera: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
