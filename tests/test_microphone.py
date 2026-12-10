import unittest

from zelux_drivers.d1.microphone import Aic3104Inputs
from zelux_drivers.errors import SpeakerError


class MicrophoneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controls = {f"{side} PGA Mixer {pin} Switch": "off" for side in ("Left", "Right")
                         for pin in ("Line1L", "Line1R", "Mic2L", "Mic2R")}
        self.controls["PGA Capture Switch"] = "off,off"
        self.fail = None

        async def mixer(op, name, *args):
            previous = self.controls[name]
            if op == "cset":
                if self.fail == name:
                    self.fail = None
                    raise SpeakerError("mixer offline")
                self.controls[name], = args
            return f"  : values={previous}\n"
        self.inputs = Aic3104Inputs(mixer)

    async def test_each_source_replaces_the_previous_adc_route(self):
        for source, lanes, pga, channel in [
            ("j2-j9", ("Left PGA Mixer Line1L Switch", "Right PGA Mixer Line1R Switch"), "on,on", "mix"),
            ("mk1", ("Right PGA Mixer Mic2R Switch",), "off,on", "right"),
            ("j2", ("Left PGA Mixer Line1L Switch",), "on,off", "left"),
            ("j9", ("Right PGA Mixer Line1R Switch",), "off,on", "right"),
        ]:
            with self.subTest(source=source):
                route = await self.inputs.apply(source)
                self.assertEqual({k for k, v in self.controls.items() if v == "on"}, set(lanes))
                self.assertEqual(self.controls["PGA Capture Switch"], pga)
                self.assertEqual((route["channels"], route["rate"], route["channel"]), (2, 48000, channel))

    async def test_failed_reroute_restores_every_switch(self):
        await self.inputs.apply("mk1")
        before = self.controls.copy()
        self.fail = "PGA Capture Switch"
        with self.assertRaises(SpeakerError):
            await self.inputs.apply("j2-j9")
        self.assertEqual(self.controls, before)
        with self.assertRaises(SpeakerError):
            await self.inputs.apply("j2,j9,mk1")
        self.assertEqual(self.controls, before)
