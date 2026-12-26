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
- **报错拦截** — 按关键词拦截或转发 LLM 报错信息，默认直接拦截（`block`）
- **假艾特解析** — 将 LLM 输出的 `@昵称`、`@QQ号`、`[at:xxx]` 转换为真实 At 组件，支持全文任意位置、多处匹配，并自动避开邮箱地址
- **多规则文本清洗** — 支持多条清理规则（支持直接删除正则与 `正则 => 替换文本` 去壳替换），自动保护 ```` ```...``` ```` 代码块，可选清理 emoji
- **智能分段接管（v2.0 新增）** — 当 AstrBot 开启「分段回复」时自动接管切分逻辑，保护成对引号、括号、星号（`**`/`*`）与代码块不被切断，支持密集符号粘合、最小分段字数合并与分段后正则清理，同时完整保留框架原生的延迟发送、TTS、长文转图和合并转发
- **智能引用（实验性）** — 消息被顶时自动引用原消息，实时读取框架「引用回复」配置，开启时自动让步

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
| `error.keywords` | 报错检测关键词列表 | `请求失败, 出现异常, 响应错误:, BadRequestError` |
| `error.mode` | 报错处理模式（`block` / `forward` / `ignore`） | `block` |
| `only_llm_result` | 仅处理 LLM 消息 | `true` |
| `parse_at` | 解析假艾特（自动避开邮箱地址） | `true` |
| `clean.text_threshold` | 文本清理长度阈值（`0` = 不执行清理） | `0` |
| `clean.cleanup_rules` | 多条清理规则列表（支持直接删除或 `正则 => 替换文本`） | 中括号/小括号/情绪标签/特殊符号 |
| `clean.protect_code_block` | 清理时保护 ```` ```...``` ```` 代码块 | `true` |
| `clean.cleanup_emoji` | 清理 emoji（代码块内不受影响） | `true` |
| `smart_split.enable` | 启用智能分段接管（需框架已开分段回复） | `true` |
| `smart_split.protect_pairs` | 保护成对引号/括号/星号/代码块不被切断 | `true` |
| `smart_split.split_chars` | 分段触发标点（支持 `\n`） | `。？！?!~…\n` |
| `smart_split.max_segments` | 单条回复最大分段数（`0` 不限制） | `5` |
| `smart_split.min_segment_length` | 最小有效分段字数（防孤立标点单独成段） | `2` |
| `smart_split.dense_pair_threshold` | 密集引号/星号粘合阈值（`0` 关闭） | `3` |
| `smart_split.cleanup_regex` | 分段后清理符号正则（如 `。$` 去句末句号） | `""` |
| `smart_reply` | 智能引用（框架开了引用则实时自动让步） | `true` |

## 更新日志

### v2.0.0
- 新增 **智能分段接管（`smart_split`）**：自动接管框架正则分段，保护成对引号/括号/星号/代码块，支持密集符号粘合、碎片合并与分段后清理，同时保留原生延迟发送/TTS/转图/转发
- 文本清洗升级为多条规则列表（`cleanup_rules`），支持 `正则 => 替换文本` 去壳模式与代码块保护（`protect_code_block`）
- 假艾特解析优化：自动避开邮箱地址
- 智能引用优化：实时读取框架配置，无需重启即可自动让步

## 致谢

感谢 [Zhalslar](https://github.com/Zhalslar) 的原版 [astrbot_plugin_outputpro](https://github.com/Zhalslar/astrbot_plugin_outputpro) 插件。
