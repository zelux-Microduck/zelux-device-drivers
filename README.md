# ZELUX Device Drivers

舵机、ToF、摄像头、风扇、IMU 和扬声器的可插拔驱动实现。本仓库独立于 Device Agent 发布。

当前首批迁移内容：

- Feetech STS/SCS 舵机总线；
- VL53L5CX ToF；
- QMI8658、MPU6050、ICM42688 IMU；
- 通过 zelux-fan 管理 PWM/Tach 风扇，板卡引脚映射由设备端 profile 提供。
- V4L2 / libcamera 摄像头。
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

迁移期 Agent 仍保留一份内置驱动作为兼容回退。下一步由 Agent 优先加载本包，验证完成后
删除重复实现。驱动包和固件包的清单 Schema 由 `zelux-protocol` 维护。
