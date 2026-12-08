class DriverHardwareError(RuntimeError):
    """驱动访问硬件失败。Agent 在边界处把它转换为公共错误码。"""


class SpeakerError(DriverHardwareError):
    def __init__(self, message: str, code: str = "unavailable") -> None:
        super().__init__(message)
        self.code = code


def hardware(message: str) -> DriverHardwareError:
    return DriverHardwareError(message)
