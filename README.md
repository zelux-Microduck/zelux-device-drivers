# ZELUX Device Drivers

舵机、ToF、摄像头、风扇、IMU 和扬声器的可插拔驱动实现。本仓库独立于 Device Agent 发布。

当前首批迁移内容：

- Feetech STS/SCS 舵机总线；
- VL53L5CX ToF；
- QMI8658、MPU6050、ICM42688 IMU；
- 通过 zelux-fan 管理 PWM/Tach 风扇，板卡引脚映射由设备端 profile 提供。
- V4L2 / libcamera 摄像头。普通 USB 摄像头走 V4L2，Orange Pi CSI 的 sunxi-vin 使用独立的 ISP 进程。
- D1 HAT 的 TLV320AIC3104 扬声器，提供音量、静音、试音和媒体播放设备。

业务侧使用稳定型号 ID 创建驱动，不直接导入实现类：

```python
from zelux_drivers import create, descriptors

print([item.to_dict() for item in descriptors("imu")])
imu = create("zelux.imu.multi-i2c", ctx)
```

内置型号 ID：

- `zelux.servo.feetech-sts-scs`
- `zelux.tof.st-vl53l5cx`
- `zelux.camera.v4l2-libcamera`
- `zelux.fan.radxa-pwm` 是共享服务驱动的稳定 ID，Radxa 和 Orange Pi 都使用此 ID。设备清单决定风扇数量，驱动从服务读取实例和运行状态。
- `zelux.imu.multi-i2c`
- `zelux.speaker.aic3104`

```powershell
python -m pip install -e .
python -m compileall -q src
```

摄像头驱动通过 `CameraDriver.snapshot()` 提供拍照，通过可选的 `CameraPreviewDriver.preview_frames()`
逐帧输出 JPEG。驱动可在 `info()` 中分别给出 `snapshot_available` 和 `preview_available`。
Agent 负责照片历史和预览的 HTTP 接口，关闭预览时会关闭帧迭代器，并等待驱动释放设备。

驱动包和固件包的清单 Schema 由 `zelux-protocol` 维护。
