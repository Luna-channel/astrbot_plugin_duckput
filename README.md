<div align="center">

# astrbot_plugin_duckput

_输出优化鸭鸭魔改版 — [AstrBot](https://github.com/AstrBotDevs/AstrBot) 输出增强插件_

[![License](https://img.shields.io/badge/License-MIT-green.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-3.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)

</div>

## 介绍

基于 [Zhalslar/astrbot_plugin_outputpro](https://github.com/Zhalslar/astrbot_plugin_outputpro) v1.0.9 重构的轻量魔改版，保留核心能力，降低耦合压力。

**主要功能：**
- **报错拦截** — 按关键词拦截或转发 LLM 报错信息，默认直接拦截（block）
- **假艾特解析** — 将 LLM 输出的 `@昵称` `@QQ号` `[at:xxx]` 转换为真实 At 组件，支持文本任意位置、多个匹配
- **文本清洗** — 单正则一次性清理中括号/小括号/情绪标签/特殊符号，可选清理 emoji
- **智能引用（实验性）** — 消息被顶时自动引用原消息，与框架「引用回复」自动兼容

**相比原版的变化：**
- 移除：人机发言拦截、复读拦截、概率艾特
- 修复：假艾特正则去掉 `^` 锚点，从仅匹配句首改为全文匹配
- 优化：7 项文本清理合并为 1 个可自定义正则
- 新增：smart_reply 自动检测框架引用回复设置，开启时自动让步

## 安装

```bash
cd /AstrBot/data/plugins
git clone https://github.com/Luna-channel/astrbot_plugin_duckput
# 然后在 AstrBot 控制台重启
```

## 配置说明

安装后在 AstrBot 控制台的插件配置页面调整参数，各项均有提示说明。

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| error.keywords | 报错检测关键词列表 | 请求失败, 出现异常, 响应错误:, BadRequestError |
| error.mode | 报错处理模式 (block/forward/ignore) | block |
| only_llm_result | 仅处理 LLM 消息 | true |
| parse_at | 解析假艾特 | true |
| clean.text_threshold | 文本清理长度阈值 (0=不清理) | 150 |
| clean.cleanup_pattern | 清理正则表达式 | `\[.*?\]\|[（(].*?[）)]\|&&.*?&&\|[#%~]` |
| clean.cleanup_emoji | 清理 emoji | true |
| smart_reply | 智能引用 (框架开了引用则自动跳过) | false |

## 致谢

感谢 [Zhalslar](https://github.com/Zhalslar) 的原版 [astrbot_plugin_outputpro](https://github.com/Zhalslar/astrbot_plugin_outputpro) 插件。
