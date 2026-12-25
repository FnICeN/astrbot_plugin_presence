# MQTT 接入

上报端负责判断设备状态，Presence 负责决定何时唤醒 Agent。以手机为例，断开 Wi-Fi 后先等 3 分钟，期间重连就上报 `home_present`。超过 3 分钟仍未连接则上报 `home_left`，再次接入时上报 `home_arrived`。

## 发布事件

通过 TLS 向 `orbit/presence/event` 发布一条 JSON 消息。使用 QoS 1，关闭 Retain。

```json
{
  "v": 1,
  "id": "1234567890abcdef1234567890abcdef",
  "type": "home_arrived",
  "ts": 1798020000
}
```

每次发布时将 `ts` 替换为当前 Unix 时间戳（秒），使用 `uuid.uuid4().hex` 生成 32 位小写十六进制 ID。重试同一事件时沿用原 ID。消息只包含上述四个字段，最大 512 字节，有效期 90 秒，允许时钟快 10 秒。

| 事件 | 含义 | 唤醒 Agent |
| --- | --- | :---: |
| `home_arrived` | 回家 | 是 |
| `home_left` | 离家 | 否 |
| `home_present` | 手机在线或短暂断开后恢复 | 否 |
| `home_unknown` | 手机状态未知 | 否 |
| `laptop_online` | 笔记本上线 | 是 |
| `laptop_offline` | 笔记本离线 | 是 |
| `laptop_unknown` | 笔记本状态未知 | 否 |

事件 ID 去重 24 小时，回家问候默认冷却 30 分钟。笔记本连续上报相同状态只记录一次变化。

## 自定义上报端

将下面的函数接入已有的 Python MQTT 客户端。手机回家时调用 `publish_event(client, "home_arrived")`，笔记本上线时调用 `publish_event(client, "laptop_online")`。

```python
import json
import time
import uuid


def publish_event(client, kind):
    event = {
        "v": 1,
        "id": uuid.uuid4().hex,
        "type": kind,
        "ts": int(time.time()),
    }
    return client.publish(
        "orbit/presence/event", json.dumps(event), qos=1, retain=False
    )
```

## Broker 与模拟器

插件使用 `presence-listener` 订阅，模拟器使用 `presence-reporter` 发布。Mosquitto ACL 示例：

```text
user presence-listener
topic read orbit/presence/event

user presence-reporter
topic write orbit/presence/event
```

[setup_broker.py](setup_broker.py) 用于已有的 Orbit 部署，容器名为 `orbit-mqtt`，挂载目录为 `/opt/orbit-mqtt`。它会更新密码文件与 ACL，向容器发送 HUP，并将凭据与备份保存至 `/root/orbit-presence/`。

在仓库根目录运行模拟器，添加 `--burst` 可以连发三次，检查去重和冷却。

```bash
python scripts/simulate.py --host mqtt.example.com --dir ./credentials --burst
```

等待上一次回家冷却结束后再测试，预期日志依次为 `accepted`、`duplicate`、`cooldown`。
