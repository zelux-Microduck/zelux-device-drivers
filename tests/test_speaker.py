import asyncio
import io
import struct
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from zelux_drivers import create
from zelux_drivers.d1 import speaker
from zelux_drivers.errors import SpeakerError


class SpeakerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        async def play(wav, *, kind):
            self.assertEqual(kind, "test")
            self.played.append(wav)
        ctx = SimpleNamespace(hub=SimpleNamespace(audio=SimpleNamespace(play_wav=play)))
        self.driver = create("zelux.speaker.aic3104", ctx)
        self.values = {"PCM Playback Volume": "127,127", "Line DAC Playback Volume": "118,118",
                       "Line Playback Switch": "on,on"}
        self.played = []

        async def alsa(*args):
            self.assertEqual(args[:3], ("amixer", "-c", "aic3104"))
            name = args[4].removeprefix("name=")
            if args[3] == "cset":
                self.values[name] = args[5]
            return f"  : values={self.values[name]}\n"

        self.alsa = self.enterContext(patch.object(speaker, "_alsa", side_effect=alsa))

    async def test_volume_and_mute_keep_the_line_gain_and_last_nonzero_volume(self):
        state = await self.driver.set_volume(50)
        self.assertEqual(self.values["PCM Playback Volume"], "115,115")
        self.assertEqual(state["volume"], 50)
        self.assertTrue(state["can_test"])
        muted = await self.driver.set_volume(0)
        self.assertTrue(muted["muted"])
        self.assertEqual(muted["volume"], 50)
        with self.assertRaises(SpeakerError) as error:
            await self.driver.play_test()
        self.assertEqual(error.exception.code, "not_ready")
        self.assertFalse(self.played)
        self.assertTrue((await self.driver.set_volume(25))["muted"])
        unmuted = await self.driver.set_muted(False)
        self.assertEqual(unmuted["volume"], 25)
        self.assertTrue(unmuted["can_test"])
        self.assertEqual(self.values["Line DAC Playback Volume"], "118,118")

    async def test_rejected_requests_do_not_access_the_card(self):
        for invalid in (-1, True, 101, "50"):
            with self.assertRaises(SpeakerError) as error:
                await self.driver.set_volume(invalid)
            self.assertEqual(error.exception.code, "denied")
        with self.assertRaises(SpeakerError) as error:
            await self.driver.set_muted(1)
        self.assertEqual(error.exception.code, "denied")
        self.alsa.assert_not_awaited()

    async def test_driver_reports_why_output_cannot_be_tested(self):
        for control, value, expected in [
            ("Line Playback Switch", "off,on", "左右声道"),
            ("Line Playback Switch", "off,off", "静音"),
            ("PCM Playback Volume", "0,0", "音量为零"),
        ]:
            with self.subTest(control=control, value=value), patch.dict(self.values, {control: value}):
                state = await self.driver.status()
                self.assertTrue(state["available"])
                self.assertFalse(state["can_test"])
                self.assertIn(expected, state["reason"])
                with self.assertRaises(SpeakerError) as failure:
                    await self.driver.play_test()
                self.assertEqual(str(failure.exception), state["reason"])
                self.assertFalse(self.played)

    async def test_bad_controls_make_status_unavailable_and_block_writes(self):
        for bad_value in ["unparseable", "119,119"]:
            self.values["Line DAC Playback Volume"] = bad_value
            status = await self.driver.status()
            self.assertFalse(status["available"])
            with self.assertRaises(SpeakerError) as error:
                await self.driver.set_muted(True)
            self.assertEqual(error.exception.code, "unavailable")
            self.assertEqual(status["reason"], str(error.exception))
            self.assertEqual(self.values["Line Playback Switch"], "on,on")

    async def test_playback_writes_the_board_chime_to_the_right_and_left_channels(self):
        self.assertTrue((await self.driver.play_test())["test_played"])
        with wave.open(io.BytesIO(self.played[0])) as wav:
            self.assertEqual((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (48000, 2, 2))
            self.assertEqual(wav.getnframes(), 65280)
            frames = list(struct.iter_unpack("<hh", wav.readframes(wav.getnframes())))
        self.assertTrue(all(left == right for left, right in frames))
        right = [sample for _, sample in frames]  # J1 is connected to the right amplifier.
        self.assertFalse(any(right[:4800]))
        offset = 4800
        for peak in (2621, 4587, 6553):
            note = right[offset:offset + 15360]
            self.assertAlmostEqual(max(map(abs, note)), peak, delta=1)
            self.assertEqual((note[0], note[-1]), (0, 0))
            self.assertLessEqual(max(map(abs, note[:240])), peak / 2 + 1)
            self.assertLessEqual(max(map(abs, note[-240:])), peak / 2 + 1)
            self.assertFalse(any(right[offset + 15360:offset + 20160]))
            offset += 20160


class SpeakerProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_and_cancellation_reap_the_alsa_process(self):
        driver = create("zelux.speaker.aic3104", None)
        for failure in (asyncio.TimeoutError(), asyncio.CancelledError()):
            child = Mock(returncode=None, communicate=AsyncMock(side_effect=failure), wait=AsyncMock())
            with patch("asyncio.create_subprocess_exec", return_value=child):
                if isinstance(failure, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await driver.status()
                else:
                    status = await driver.status()
                    self.assertFalse(status["available"])
                    self.assertIn("超时", status["reason"])
            child.kill.assert_called_once_with()
            child.wait.assert_awaited_once_with()
