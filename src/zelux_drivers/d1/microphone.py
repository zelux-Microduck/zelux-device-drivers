"""Analog source selection on the D1 AIC3104. No PCM descriptors are opened here."""
from __future__ import annotations

import asyncio
import re

from ..errors import SpeakerError


class Aic3104Inputs:
    default = "mk1"
    # D1 schematic sheet 6: C10 -> MIC2R, C41 -> MIC1LP, C40 -> MIC1RP.
    routes = {
        "mk1": ("板载 MK1", None, "Mic2R", "right"),
        "j2": ("外接 J2", "Line1L", None, "left"),
        "j9": ("外接 J9", None, "Line1R", "right"),
        "j2-j9": ("J2 左 / J9 右", "Line1L", "Line1R", "mix"),
    }

    def __init__(self, mixer):
        self._mixer = mixer
        self._lock = asyncio.Lock()

    def describe(self, source):
        if not isinstance(source, str) or source not in self.routes:
            raise SpeakerError("未知的 D1 麦克风输入", "denied")
        return {"device": "hw:CARD=aic3104,DEV=0", "rate": 48000, "channels": 2,
                "channel": self.routes[source][3]}

    def options(self):
        return [{"id": key, "name": route[0]} for key, route in self.routes.items()]

    async def apply(self, source):
        route = self.describe(source)
        _, left, right, _ = self.routes[source]
        # Snapshot first. A missing mixer control must not leave a partial route.
        desired = {}
        for side, active in (("Left", left), ("Right", right)):
            for pin in ("Line1L", "Line1R", "Mic2L", "Mic2R"):
                desired[f"{side} PGA Mixer {pin} Switch"] = "on" if pin == active else "off"
        desired["PGA Capture Switch"] = ",".join("on" if pin else "off" for pin in (left, right))
        async with self._lock:
            previous = {}
            for name in desired:
                output = await self._mixer("cget", name)
                match = re.search(r"^\s*: values=((?:on|off)(?:,(?:on|off))?)\s*$", output, re.MULTILINE)
                if not match:
                    raise SpeakerError(f"无法读取麦克风路由 {name}")
                previous[name] = match[1]
            changed = []
            try:
                for name, value in desired.items():
                    if previous[name] != value:
                        changed.append(name)
                        await self._mixer("cset", name, value)
            except (Exception, asyncio.CancelledError):
                errors = []
                for name in reversed(changed):
                    try:
                        await self._mixer("cset", name, previous[name])
                    except Exception as exc:
                        errors.append(f"{name}: {exc}")
                if errors:
                    raise SpeakerError("恢复原麦克风路由失败，需重新选择输入：" + "，".join(errors))
                raise
        return route
