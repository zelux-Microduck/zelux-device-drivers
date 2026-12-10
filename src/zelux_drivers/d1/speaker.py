"""ALSA line output feeding the D1 HAT speaker amplifier."""
from __future__ import annotations

import asyncio
import io
import math
import os
import re
import struct
import wave

from ..errors import SpeakerError
from .microphone import Aic3104Inputs


_CARD = "aic3104"
_PCM = "PCM Playback Volume"
_LINE_DAC = "Line DAC Playback Volume"
_LINE_SWITCH = "Line Playback Switch"


async def _alsa(*command: str) -> str:
    try:
        child = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as exc:
        raise SpeakerError(f"无法运行 {command[0]}：{exc.strerror}") from None
    try:
        output, error = await asyncio.wait_for(child.communicate(), timeout=3)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise SpeakerError("声卡操作超时，请刷新状态") from None
    if child.returncode:
        reason = error.decode(errors="replace").strip().splitlines()
        raise SpeakerError(reason[-1] if reason else "声卡操作失败")
    return output.decode(errors="replace")


async def _mixer(action: str, control: str, *values: str) -> str:
    return await _alsa("amixer", "-c", _CARD, action, f"name={control}", *values)


async def _values(control: str, pattern: str) -> tuple[str, str]:
    output = await _mixer("cget", control)
    match = re.search(rf"^\s*: values=({pattern}),({pattern})\s*$", output, re.MULTILINE)
    if not match:
        raise SpeakerError(f"无法读取声卡控件 {control}")
    return match.groups()


def _test_tone() -> bytes:
    sample_rate = 48000
    note_frames = sample_rate * 320 // 1000
    fade_frames = sample_rate // 100
    silence = bytes((sample_rate // 10) * 4)
    samples = bytearray(silence)
    for frequency, level in ((440, 0.08), (880, 0.14), (1320, 0.20)):
        for index in range(note_frames):
            envelope = min(index, note_frames - 1 - index, fade_frames) / fade_frames
            value = round(32767 * level * envelope * math.sin(2 * math.pi * frequency * index / sample_rate))
            samples.extend(struct.pack("<hh", value, value))
        samples.extend(silence)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(samples)
    return output.getvalue()


class Aic3104Speaker:
    playback_device = f"plughw:CARD={_CARD},DEV=0"

    def __init__(self, ctx=None) -> None:
        self._lock = asyncio.Lock()
        self._ctx = ctx
        self.inputs = Aic3104Inputs(_mixer)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def info(self) -> dict:
        return {"driver": "zelux.speaker.aic3104", "device": self.playback_device}

    async def _read_state(self) -> dict:
        pcm = tuple(map(int, await _values(_PCM, r"\d{1,3}")))
        dac = tuple(map(int, await _values(_LINE_DAC, r"\d{1,3}")))
        switches = await _values(_LINE_SWITCH, "on|off")
        if any(value > 127 for value in pcm) or any(value > 118 for value in dac):
            raise SpeakerError("声卡控件超出 D1 档案支持的范围")
        volume = None
        if pcm[0] == pcm[1]:
            volume = max(1, round(100 * 10 ** ((pcm[0] - 127) / 40))) if pcm[0] else 0
        state = {
            "available": True,
            "volume": volume,
            "muted": switches == ("off", "off"),
            "line_balanced": switches[0] == switches[1],
            "can_test": switches == ("on", "on") and all(pcm) and all(dac),
        }
        if not state["line_balanced"]:
            state["reason"] = "左右声道静音状态不同，请统一静音或取消静音后再试音。"
        elif state["muted"]:
            state["reason"] = "已静音，请先取消静音再试音。"
        elif not state["can_test"]:
            state["reason"] = "PCM 或 Line DAC 声道音量为零，请检查输出音量。"
        return state

    async def status(self) -> dict:
        async with self._lock:
            try:
                return await self._read_state()
            except SpeakerError as exc:
                return {"available": False, "reason": str(exc)}

    async def set_volume(self, percent: int) -> dict:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise SpeakerError("音量必须是 0 到 100 的整数", "denied")
        async with self._lock:
            await self._read_state()
            if percent == 0:
                await _mixer("cset", _LINE_SWITCH, "off,off")
            else:
                # The PCM control advances in 0.5 dB steps; retain the mute switch.
                raw = round(127 + 40 * math.log10(percent / 100))
                await _mixer("cset", _PCM, f"{raw},{raw}")
            return await self._read_state()

    async def set_muted(self, muted: bool) -> dict:
        if type(muted) is not bool:
            raise SpeakerError("必须明确指定静音状态", "denied")
        async with self._lock:
            await self._read_state()
            await _mixer("cset", _LINE_SWITCH, "off,off" if muted else "on,on")
            return await self._read_state()

    async def test_signal(self) -> tuple[dict, bytes]:
        async with self._lock:
            current = await self._read_state()
            if not current["can_test"]:
                raise SpeakerError(current["reason"], "not_ready")
            return current, _test_tone()

    async def play_test(self) -> dict:
        current, wav = await self.test_signal()
        owner = getattr(getattr(self._ctx, "hub", None), "audio", None)
        if owner is None:
            raise SpeakerError("主控音频服务未就绪", "not_ready")
        await owner.play_wav(wav, kind="test")
        return {**current, "test_played": True}
