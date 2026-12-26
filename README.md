# Presence · 让 AstrBot 感知环境变化

> 下午出门前，你跟 Agent 提了一句，今天要去面试。晚上推开家门，桌上的小屏幕亮起一行字。
>
> **“回来啦，今天面试还顺利吗？”**

Presence 通过 MQTT 接收家里的设备事件，唤醒你平时聊天的 AstrBot Agent。它会结合最近的对话和长期记忆，决定打个招呼，还是安静地等你开口。

## 自定义环境事件（开发中）

在插件配置页的「自定义环境事件」添加一条规则，填写 MQTT 事件标识、状态分组和观测事实。可以只记录供查询、让聊天时的 Agent 看见，或允许 Agent 主动回应。自定义事件默认采用第二种方式。插件默认保留手机和笔记本预设，可单独关闭。

例如，给书桌灯配置同属 `desk_lamp` 的 `lamp_on` 和 `lamp_off`，聊天时只会注入该灯最近一次有效的状态。给空气质量传感器配置独立分组，读数持续偏高时允许 Agent 主动提醒，回落时安静地更新状态。

## 手机和笔记本预设

| 家里发生的事                       | Agent 的反应             |
| ---------------------------------- | ------------------------ |
| 手机离开家庭网络一段时间后重新接入 | 可能会欢迎你回家         |
| 笔记本接入家庭网络                 | 可能会给刚开工的你打打气 |
| 笔记本断开连接                     | 可能会提醒你休息一下     |
| 手机离家、短暂重连或设备状态未知   | 只更新状态               |

问候可以显示在 **Orbit 桌面屏** 上，也可以发到 **微信私聊**。你还可以直接问它“我上次是什么时候回家的？”，或发送 `/presence` 查看最近 24 小时的记录。

## 快速开始

### 1. 接入 MQTT

在 AstrBot 插件管理页通过仓库地址安装 Presence。

```text
https://github.com/FnICeN/astrbot_plugin_presence
```

为 MQTT 账号 `presence-listener` 开通主题 `orbit/presence/event` 的订阅权限。将下面两个文件放进 AstrBot 的数据目录。

```text
data/plugin_data/astrbot_plugin_presence/
├── ca.pem                   # Broker 的 CA 证书
└── presence-listener.pass   # 订阅账号的密码
```

在插件设置中填写 MQTT 主机，TLS 端口默认为 `8883`。

### 2. 绑定对话

在微信私聊里发送 `/sid`，将返回的 UMO 填入插件的「绑定私聊 UMO」。选择问候的去向，启用插件并重载。

| 想收到问候的地方 | 插件设置                                          |
| ---------------- | ------------------------------------------------- |
| Orbit 桌面屏     | 安装 `astrbot_plugin_orbit`，开启「投字到 Orbit」 |
| 微信私聊         | 开启「主动发送到绑定的私聊」                      |
| 两边都要         | 同时开启这两项                                    |

只用微信时，关闭默认开启的 Orbit 投字即可。

### 3. 模拟一次回家

给发布账号 `presence-reporter` 开通同一主题的发布权限。把 `ca.pem` 和密码文件 `presence-reporter.pass` 放到本机的 `credentials/` 目录。在仓库根目录执行以下命令，将示例域名换成自己的 Broker 地址。

```bash
python -m pip install -r requirements.txt
python scripts/simulate.py --host mqtt.example.com --dir ./credentials
```

回到绑定的私聊发送 `/presence`。看到新的回家时间，说明事件已经送达。若 Agent 选择了 `SKIP`，也能在这里查到。

## 常见问题

**一定要用小米路由器或 Home Assistant 吗？**

只要能按约定发布 MQTT 消息就能接入。我的做法是用 Home Assistant 监听小米路由器的设备接入与断开事件。详见 [MQTT 事件格式和接入示例](scripts/README.md)。

**Agent 会记得自己选择过静默吗？**

会。默认情况下，Agent 会在当前对话中记下发生了什么、说了什么，或是选择了静默。自动事件带有「非用户发言」标记。启用 [LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory) 后，微信私聊还可以检索已有记忆，自动问候和静默决定不会参与长期记忆总结。

---

开发环境为 AstrBot 4.25.5、微信 `weixin_oc` 和 LivingMemory 2.18.1。主会话使用 AstrBot 内置 Agent，保留默认的模型跟随、人格跟随和历史条数设置即可。

[MQTT 接入](scripts/README.md) · [本地测试](tests/README.md) · [插件配置](_conf_schema.json)
