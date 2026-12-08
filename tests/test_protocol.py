import pytest

from zelux_drivers.radxa.servo import CENTER, FakeLink, ServoProto, checksum, frame, plan_center_offsets, sync_write_frame


def test_checksum():
    assert checksum(bytes([1, 2, 3])) == 249


def test_frame_header():
    packet = frame(1, 3, b"")
    assert packet[:3] == bytes([0xFF, 0xFF, 1])


def test_sync_write_has_broadcast_id():
    packet = sync_write_frame(42, 2, [(1, b"\x00\x08"), (2, b"\x10\x08")])
    assert packet[2] == 0xFE


def test_center_batch_keeps_sign_magnitude_and_single_turn_bounds():
    rows = {20: {"pos": 1956, "offset": 46}, 21: {"pos": 4095, "offset": 0}}
    assert plan_center_offsets(rows) == {20: -46, 21: 2047}
    rows.update({10: {"pos": 32856, "offset": 0}, 11: {"pos": 4147, "offset": 0}})
    with pytest.raises(ValueError) as error:
        plan_center_offsets(rows)
    assert "10 号寄存器 56 原始值 32856（0x8058），解码位置 -88" in str(error.value)
    assert "11 号寄存器 56 原始值 4147（0x1033），解码位置 4147" in str(error.value)


def test_full_angle_calibration_requires_verified_single_turn_profile():
    observed = {"pos": 32856, "offset": 0, "mode": 4, "phase": 52, "min_angle": 0,
                "max_angle": 4095, "identity": [3, 46, 0, 10, 31]}
    for mode in (0, 4):
        assert plan_center_offsets({23: {**observed, "mode": mode}}) == {23: 1960}
    for change in ({"mode": 3}, {"mode": 1}, {"min_angle": 0, "max_angle": 0},
                   {"mode": 3, "pos": 2048}, {"max_angle": 0, "pos": 2048}, {"torque": True},
                   {"phase": 36}, {"identity": [3, 45, 0, 10, 31]}, {"identity": [3, 46, 1, 10, 31]},
                   {"identity": [3, 46, 0, 11, 31]}, {"pos": 4096}):
        with pytest.raises(ValueError):
            plan_center_offsets({23: {**observed, **change}})


@pytest.mark.parametrize(("raw", "offset"), [(4147, -1997), (4162, -1982), (4210, -1934),
                                              (32856, 1960), (4198, -1946)])
def test_fake_hd1910_native_center_with_full_angle_feedback(raw, offset):
    link = FakeLink()
    proto = ServoProto(link, retries=1, timeout=0.03)
    link.regs[11][56] = raw
    assert proto.calibrate_to(11, CENTER)
    readback = proto.read_servo(11, True)
    assert (readback["pos"], readback["offset"]) == (CENTER, offset)
