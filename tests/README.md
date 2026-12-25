# 本地测试

在仓库根目录运行事件测试，覆盖消息校验、去重、冷却和状态变化。只依赖 Python 标准库。

```bash
python -m unittest -v
```

## AstrBot 集成测试

在独立的 Python 3.12 环境中安装 AstrBot 4.25.5 和本插件的依赖。将仓库目录命名为 `astrbot_plugin_presence`，从它的上一级目录执行下列命令。

| 命令 | 检查内容 | 额外依赖 |
| --- | --- | --- |
| `python -m astrbot_plugin_presence.tests.check_binding` | 对话绑定、历史写回、并发切换 | 无 |
| `python -m astrbot_plugin_presence.tests.check_native` | 事件总线、主会话、记忆权限和静默 | 将 LivingMemory 2.18.1 源码作为 `livingmemory` 包放入导入路径 |
| `python -m astrbot_plugin_presence.tests.check_local` | 本机 TLS Broker、重连、消息投递 | `amqtt==0.11.3`、`cryptography` 和 `astrbot_plugin_orbit` |

将 `xiaomi_presence_reporter` 的源码目录加入 `PYTHONPATH` 后，可给 `check_local` 追加 `--reporter` 测试真实的事件编码。集成测试使用临时数据库、模拟模型和模拟投递。
