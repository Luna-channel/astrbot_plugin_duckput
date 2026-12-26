from contextvars import ContextVar
import re
from collections import OrderedDict

import emoji
from pydantic import BaseModel, Field

from astrbot import logger
from astrbot.api.event import MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import (
    At,
    BaseMessageComponent,
    Plain,
    Reply,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent

# =============================================================================
# 1. 框架分段切分接管器（仅跳过框架自带正则切分，完整保留 TTS/T2I/转发/延迟发送）
# =============================================================================

_duckput_skip_framework_split: ContextVar[bool] = ContextVar(
    "_duckput_skip_framework_split",
    default=False,
)

# 与 AstrBot ResultDecorateStage 保持一致的不分段平台列表
_UNSUPPORTED_SEG_PLATFORMS = frozenset(
    {
        "qq_official_webhook",
        "weixin_official_account",
        "dingtalk",
    }
)


class _SegmentedReplyFlagDescriptor:
    """挂在 ResultDecorateStage.enable_segmented_reply 上的协程安全描述符。

    当 duckput 已经完成当前事件的智能分段时，仅对该次事件返回 False，
    从而跳过框架内置的粗暴正则切分，同时完整保留后续 TTS / T2I / 合并转发
    以及 RespondStage 的逐段延迟发送。
    """

    _is_duckput_descriptor = True

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        real_val = instance.__dict__.get("enable_segmented_reply", False)
        if _duckput_skip_framework_split.get():
            _duckput_skip_framework_split.set(False)
            return False
        return real_val

    def __set__(self, instance, value):
        instance.__dict__["enable_segmented_reply"] = value


def _install_framework_split_hijack() -> bool:
    """安装框架分段切分拦截器（幂等，重复调用安全）。"""
    try:
        from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage

        existing = ResultDecorateStage.__dict__.get("enable_segmented_reply")
        if getattr(existing, "_is_duckput_descriptor", False):
            return True
        ResultDecorateStage.enable_segmented_reply = _SegmentedReplyFlagDescriptor()  # type: ignore[assignment]
        logger.info("[Duckput] 已挂载智能分段接管器（自动接管框架切分，保留原生发送/TTS/转图）")
        return True
    except Exception as e:
        logger.warning(f"[Duckput] 挂载智能分段接管器失败，将回退为框架原生分段: {e}")
        return False


def _uninstall_framework_split_hijack() -> None:
    """卸载框架分段切分拦截器，还原 ResultDecorateStage。"""
    try:
        from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage

        existing = ResultDecorateStage.__dict__.get("enable_segmented_reply")
        if getattr(existing, "_is_duckput_descriptor", False):
            delattr(ResultDecorateStage, "enable_segmented_reply")
            logger.info("[Duckput] 已卸载智能分段接管器")
    except Exception as e:
        logger.debug(f"[Duckput] 卸载智能分段接管器时忽略异常: {e}")


# =============================================================================
# 2. 智能文本清理器（支持多条规则、去壳替换、代码块保护）
# =============================================================================

_CODE_BLOCK_RE = re.compile(r"(```[\s\S]*?```)")


class SmartTextCleaner:
    """支持多条正则规则（删除 / 去壳替换）与代码块保护的文本清理器。"""

    def __init__(
        self,
        rules: list[str],
        protect_code_block: bool = True,
        cleanup_emoji: bool = True,
    ):
        self.protect_code_block = protect_code_block
        self.cleanup_emoji = cleanup_emoji
        self.compiled_rules: list[tuple[re.Pattern[str], str]] = []

        for raw in rules:
            if not isinstance(raw, str):
                continue
            rule_str = raw.strip()
            if not rule_str:
                continue

            if "=>" in rule_str:
                pat_str, repl = rule_str.split("=>", 1)
                pat_str = pat_str.strip()
                repl = repl.strip()
            else:
                pat_str, repl = rule_str, ""

            if not pat_str:
                continue
            try:
                self.compiled_rules.append((re.compile(pat_str), repl))
            except re.error as e:
                logger.warning(f"[Duckput] 文本清理正则无效，已跳过 ({pat_str}): {e}")

    def _clean_plain_chunk(self, text: str) -> str:
        for pattern, repl in self.compiled_rules:
            try:
                text = pattern.sub(repl, text)
            except re.error as e:
                logger.warning(f"[Duckput] 文本清理替换失败 ({pattern.pattern}): {e}")
        if self.cleanup_emoji:
            text = emoji.replace_emoji(text, replace="")
        # 压缩因删除标签/表情残留的连续多余空格（不影响换行与代码块）
        text = re.sub(r"[ \t]{2,}", " ", text)
        return text

    def clean(self, text: str) -> str:
        if not text:
            return ""
        if self.protect_code_block and "```" in text:
            parts = _CODE_BLOCK_RE.split(text)
            cleaned_parts = [
                part if (idx % 2 == 1) else self._clean_plain_chunk(part)
                for idx, part in enumerate(parts)
            ]
            result = "".join(cleaned_parts)
        else:
            result = self._clean_plain_chunk(text)

        # 清理因删除内容残留的多余空行和首尾空白
        result = re.sub(r"\n{3,}", "\n\n", result)
        return result.strip()


# =============================================================================
# 3. 智能分段引擎（成对符号保护 + 未闭合容错 + 标点不落单 + 局部粘合与上限）
# =============================================================================


class SmartTextSplitter:
    """保护成对引号、括号、星号与代码块的智能文本分段器。"""

    # 非对称成对符号（开 -> 闭）
    ASYMMETRIC_PAIRS: dict[str, str] = {
        "“": "”",
        "‘": "’",
        "《": "》",
        "（": "）",
        "(": ")",
        "【": "】",
        "[": "]",
        "「": "」",
        "『": "』",
        "{": "}",
    }

    # 对称成对标记（按长度降序，优先匹配长标记）
    SYMMETRIC_TOKENS: tuple[str, ...] = ("***", "**", "~~", "*", '"', "'", "`")

    # 允许紧贴在句末标点后的闭合符（防止单独甩到下一段开头）
    TRAILING_CLOSERS: frozenset[str] = frozenset(
        {"”", "’", "》", "）", ")", "】", "]", "」", "』", "}", '"', "'", "*"}
    )

    # 判断是否包含“实质内容”（中文、字母或数字）
    _SUBSTANTIVE_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7afA-Za-z0-9]")

    # 统计密集引号/星号对数（用于决定是否局部粘合）
    _DENSE_PAIR_RE = re.compile(
        r"“[^”]+”|\"[^\"]+\"|\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|(?<!\s)\*[^*\s][^*]*\*(?!\s)"
    )

    # 判断单段是否包含引号或星号
    _HAS_QUOTE_OR_STAR_RE = re.compile(r"[“”\"*]")

    def __init__(
        self,
        split_chars: str = "。？！?!~…\\n",
        max_segments: int = 5,
        min_segment_length: int = 2,
        dense_pair_threshold: int = 3,
        cleanup_regex: str = "",
        protect_pairs: bool = True,
    ):
        raw_chars = (split_chars or "。？！?!~…\\n").replace("\\n", "\n").replace("\\t", "\t")
        self.split_chars = set(raw_chars)
        self.max_segments = max(0, int(max_segments))
        self.min_segment_length = max(0, int(min_segment_length))
        self.dense_pair_threshold = max(0, int(dense_pair_threshold))
        self.protect_pairs = bool(protect_pairs)
        self.cleanup_pattern: re.Pattern[str] | None = None
        if cleanup_regex and cleanup_regex.strip():
            try:
                self.cleanup_pattern = re.compile(cleanup_regex)
            except re.error as e:
                logger.warning(f"[Duckput] 分段后清理符号正则无效，已忽略 ({cleanup_regex}): {e}")

    def _has_matching_asymmetric(self, text: str, start: int, opener: str, closer: str) -> bool:
        """前瞻检查非对称开启符是否存在合法闭合符，避免未闭合引号锁死全文。"""
        depth = 0
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return True
        return False

    def _has_matching_symmetric(self, text: str, start: int, token: str) -> bool:
        """前瞻检查对称标记是否存在配对闭合标记，并排除乘号、英文缩写等误判。"""
        tlen = len(token)
        n = len(text)
        prev_ch = text[start - 1] if start > 0 else ""
        next_ch = text[start + tlen] if start + tlen < n else ""

        # 排除独立乘号或无内容的空格星号，如 "2 * 3"
        if token == "*":
            if (prev_ch.isspace() or not prev_ch) and (next_ch.isspace() or not next_ch):
                return False
            if next_ch.isspace():
                return False

        # 排除英文缩写中的单引号，如 "don't", "it's"
        if token == "'" and prev_ch.isalnum():
            return False

        # 向后寻找配对的闭合 token
        pos = start + tlen
        while pos < n:
            if text.startswith("```", pos):
                end_code = text.find("```", pos + 3)
                if end_code == -1:
                    return False
                pos = end_code + 3
                continue

            if text.startswith(token, pos):
                # 防止把 ** 里的 * 误认成单个 * 的闭合，或把 *** 误认成 ** 的闭合
                if token in ("*", "**"):
                    # 计算当前位置连续 * 的数量
                    run_end = pos
                    while run_end < n and text[run_end] == "*":
                        run_end += 1
                    run_len = run_end - pos
                    if run_len != tlen:
                        pos = run_end
                        continue
                    # 闭合单星号前面不能是空白
                    if token == "*" and pos > 0 and text[pos - 1].isspace():
                        pos = run_end
                        continue

                if token == "'":
                    after_close = text[pos + 1] if pos + 1 < n else ""
                    if after_close.isalnum():
                        pos += 1
                        continue

                # 必须包裹至少 1 个非空内容，空配对如 ** 紧贴不算有效包裹
                inner = text[start + tlen : pos]
                if inner.strip():
                    return True
                return False

            pos += 1

        return False

    def _match_symmetric_token(self, text: str, pos: int) -> str | None:
        """在指定位置贪心匹配最长对称标记。"""
        for token in self.SYMMETRIC_TOKENS:
            if text.startswith(token, pos):
                # 防止 4 个以上连续星号（如 **** 分隔线）被误切
                if token in ("***", "**", "*"):
                    run_end = pos
                    while run_end < len(text) and text[run_end] == "*":
                        run_end += 1
                    if run_end - pos > 3:
                        return None
                return token
        return None

    def _is_trigger_at(self, text: str, pos: int) -> int:
        """判断当前位置是否为分段触发点，返回消耗的触发符长度（0 表示不触发）。"""
        n = len(text)
        # 优先识别英文省略号 "..."（仅当 '.' 或 '…' 在触发符集合中）
        if (
            ("…" in self.split_chars or "." in self.split_chars)
            and text.startswith("...", pos)
        ):
            end = pos
            while end < n and text[end] == ".":
                end += 1
            return end - pos

        ch = text[pos]
        if ch not in self.split_chars:
            return 0

        # 保护数字小数点 / 版本号（如 1.5, v2.0）
        if ch == ".":
            prev_ch = text[pos - 1] if pos > 0 else ""
            next_ch = text[pos + 1] if pos + 1 < n else ""
            if prev_ch.isdigit() and next_ch.isdigit():
                return 0

        return 1

    def _raw_split(self, text: str) -> list[str]:
        """第一阶段：带成对符号栈与未闭合容错的精细扫描切分。"""
        segments: list[str] = []
        buf: list[str] = []
        # 栈中保存期望的闭合标记字符串
        stack: list[str] = []

        i = 0
        n = len(text)

        while i < n:
            if self.protect_pairs:
                # 1. 代码块整块保护
                if text.startswith("```", i):
                    end_idx = text.find("```", i + 3)
                    if end_idx != -1:
                        buf.append(text[i : end_idx + 3])
                        i = end_idx + 3
                        continue
                    buf.append(text[i:])
                    break

                # 2. 如果当前在成对符号内部，优先检查是否闭合
                if stack:
                    expected = stack[-1]
                    if text.startswith(expected, i):
                        # 对星号做长度精确校验，防止 *** 里的 ** 提前闭合
                        if expected in ("*", "**"):
                            run_end = i
                            while run_end < n and text[run_end] == "*":
                                run_end += 1
                            if run_end - i == len(expected):
                                stack.pop()
                                buf.append(expected)
                                i += len(expected)
                                continue
                        else:
                            stack.pop()
                            buf.append(expected)
                            i += len(expected)
                            continue

                ch = text[i]

                # 3. 检查非对称开符号（如 “、（、《 等）
                if ch in self.ASYMMETRIC_PAIRS:
                    closer = self.ASYMMETRIC_PAIRS[ch]
                    if self._has_matching_asymmetric(text, i, ch, closer):
                        stack.append(closer)
                    buf.append(ch)
                    i += 1
                    continue

                # 4. 检查对称标记（***, **, ~~, *, ", ', `）
                sym = self._match_symmetric_token(text, i)
                if sym is not None:
                    if (not stack or stack[-1] != sym) and self._has_matching_symmetric(
                        text, i, sym
                    ):
                        stack.append(sym)
                    buf.append(sym)
                    i += len(sym)
                    continue

                # 5. 栈非空时绝对不切分
                if stack:
                    buf.append(ch)
                    i += 1
                    continue
            else:
                ch = text[i]

            # 6. 栈为空时，检查是否命中分段触发标点/换行
            trig_len = self._is_trigger_at(text, i)
            if trig_len > 0:
                # 吞掉所有连续的触发标点（如 ？！、……、~~~、\n\n）
                while i < n:
                    step = self._is_trigger_at(text, i)
                    if step > 0:
                        buf.append(text[i : i + step])
                        i += step
                    else:
                        break

                # 吞掉紧贴在句末标点后的孤立闭合符（如多余的 ”、）、**），绝不甩到下一段开头
                while i < n and text[i] in self.TRAILING_CLOSERS:
                    # 如果这个闭合符其实是下一段的新开启符（例如紧接着出现成对的 **新句** 或 "新句"），则不吞
                    if text[i] in ('"', "'", "*"):
                        next_sym = self._match_symmetric_token(text, i)
                        if next_sym and self._has_matching_symmetric(text, i, next_sym):
                            break
                    buf.append(text[i])
                    i += 1

                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                continue

            # 7. 普通字符累加
            buf.append(ch)
            i += 1

        tail = "".join(buf).strip()
        if tail:
            segments.append(tail)

        return segments

    def _merge_fragments(self, segments: list[str]) -> list[str]:
        """第二阶段：合并仅含标点/符号或过短的碎片，杜绝孤立符号成段。"""
        if len(segments) <= 1:
            return segments

        merged: list[str] = []
        pending_prefix: str = ""

        for seg in segments:
            if pending_prefix:
                seg = pending_prefix + seg
                pending_prefix = ""

            has_substantive = bool(self._SUBSTANTIVE_RE.search(seg))
            # 统计实质内容字符数
            substantive_len = len(self._SUBSTANTIVE_RE.findall(seg))

            is_tiny_fragment = (not has_substantive) or (
                self.min_segment_length > 0 and substantive_len < self.min_segment_length
            )

            if is_tiny_fragment:
                if merged:
                    merged[-1] = merged[-1] + seg
                else:
                    pending_prefix = seg
            else:
                merged.append(seg)

        if pending_prefix:
            if merged:
                merged[-1] = merged[-1] + pending_prefix
            else:
                merged.append(pending_prefix)

        return merged

    def _merge_dense_quoted_or_starred(self, text: str, segments: list[str]) -> list[str]:
        """第三阶段（规则 B）：当星号或引号过密时，将相邻含引号/星号的段落粘合到一起。"""
        if self.dense_pair_threshold <= 0 or len(segments) <= 1:
            return segments

        pair_count = len(self._DENSE_PAIR_RE.findall(text))
        if pair_count < self.dense_pair_threshold:
            return segments

        merged: list[str] = [segments[0]]
        for seg in segments[1:]:
            prev = merged[-1]
            # 如果前一段和当前段都含引号或星号，合并到同一段
            if self._HAS_QUOTE_OR_STAR_RE.search(prev) and self._HAS_QUOTE_OR_STAR_RE.search(
                seg
            ):
                joiner = "\n" if ("\n" in prev or "\n" in seg) else ""
                merged[-1] = prev + joiner + seg
            else:
                merged.append(seg)

        return merged

    def _cap_max_segments(self, segments: list[str]) -> list[str]:
        """第四阶段（规则 B）：限制最大分段数，超出部分合并到最后一段。"""
        if self.max_segments <= 0 or len(segments) <= self.max_segments:
            return segments

        head = segments[: self.max_segments - 1]
        tail = "\n".join(segments[self.max_segments - 1 :])
        head.append(tail)
        return head

    def split(self, text: str) -> list[str]:
        """执行完整智能分段流程。"""
        if not text or not text.strip():
            return []

        segments = self._raw_split(text)
        segments = self._merge_fragments(segments)
        segments = self._merge_dense_quoted_or_starred(text, segments)
        segments = self._cap_max_segments(segments)

        if self.cleanup_pattern is not None:
            cleaned: list[str] = []
            for seg in segments:
                seg = self.cleanup_pattern.sub("", seg).strip()
                if seg:
                    cleaned.append(seg)
            return cleaned

        return [s for s in segments if s.strip()]


# =============================================================================
# 4. 群状态管理
# =============================================================================


class GroupState(BaseModel):
    gid: str
    """群号"""
    last_mid: str = ""
    """群内最新消息的ID"""
    name_to_qq: OrderedDict[str, str] = Field(default_factory=lambda: OrderedDict())
    """昵称 -> QQ"""


class StateManager:
    """内存状态管理"""

    _groups: dict[str, GroupState] = {}

    @classmethod
    def get_group(cls, gid: str) -> GroupState:
        if gid not in cls._groups:
            cls._groups[gid] = GroupState(gid=gid)
        return cls._groups[gid]


# =============================================================================
# 5. 插件主类
# =============================================================================


@register("astrbot_plugin_duckput", "Luna-channel", "输出优化鸭鸭魔改版", "2.0.0")
class BetterIOPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config

        # 假艾特正则：前置边界避免误伤邮箱地址（如 abc@gmail.com）
        self.at_regex = re.compile(
            r"(?:"
            r"\[at[:：]\s*(\d+)\]"  # [at:123]
            r"|\[at[:：]\s*([^\]]+)\]"  # [at:nick]
            r"|(?<![A-Za-z0-9._%+-])@(\d{5,12})"  # @123456
            r"|(?<![A-Za-z0-9._%+-])@([\u4e00-\u9fa5\w-]{2,20})"  # @昵称
            r")\s*",
            re.IGNORECASE,
        )

        # 初始化文本清理器（兼容旧的 cleanup_pattern 与新的 cleanup_rules）
        self.cleaner = self._build_cleaner()

        # 初始化智能分段器
        self.splitter = self._build_splitter()

        # 挂载框架分段切分接管器
        self._hijack_ready = False
        if self.conf.get("smart_split", {}).get("enable", True):
            self._hijack_ready = _install_framework_split_hijack()

    def _get_admin_id(self) -> str | None:
        admins_id: list[str] = self.context.get_config().get("admins_id", [])
        return str(admins_id[0]) if admins_id else None

    def _is_framework_quote_enabled(self, umo: str | None = None) -> bool:
        try:
            cfg = self.context.get_config(umo) if umo else self.context.get_config()
            return bool(cfg.get("platform_settings", {}).get("reply_with_quote", False))
        except Exception:
            return False

    def _build_cleaner(self) -> SmartTextCleaner:
        cconf = self.conf.get("clean", {}) or {}
        rules: list[str] = []
        raw_rules = cconf.get("cleanup_rules")
        if isinstance(raw_rules, list):
            rules.extend(str(r) for r in raw_rules if r)
        # 向下兼容旧版单条正则字段
        legacy_pattern = cconf.get("cleanup_pattern", "")
        if isinstance(legacy_pattern, str) and legacy_pattern.strip():
            if legacy_pattern.strip() not in rules:
                rules.append(legacy_pattern.strip())

        return SmartTextCleaner(
            rules=rules,
            protect_code_block=bool(cconf.get("protect_code_block", True)),
            cleanup_emoji=bool(cconf.get("cleanup_emoji", True)),
        )

    def _build_splitter(self) -> SmartTextSplitter:
        sconf = self.conf.get("smart_split", {}) or {}
        return SmartTextSplitter(
            split_chars=str(sconf.get("split_chars", "。？！?!~…\\n")),
            max_segments=int(sconf.get("max_segments", 5)),
            min_segment_length=int(sconf.get("min_segment_length", 2)),
            dense_pair_threshold=int(sconf.get("dense_pair_threshold", 3)),
            cleanup_regex=str(sconf.get("cleanup_regex", "")),
            protect_pairs=bool(sconf.get("protect_pairs", True)),
        )

    async def terminate(self):
        """插件卸载时还原框架状态。"""
        _uninstall_framework_split_hijack()

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_message(self, event: AstrMessageEvent):
        """接收群消息后的状态记录。"""
        gid: str = event.get_group_id()
        if not gid:
            return
        g: GroupState = StateManager.get_group(gid)
        g.last_mid = event.message_obj.message_id

        # 缓存 "昵称 -> QQ"，为解析假艾特提供映射
        if self.conf.get("parse_at", True):
            cache_name_num = 100
            sender_id = event.get_sender_id()
            sender_name = event.get_sender_name()
            if sender_name and sender_id:
                if sender_name in g.name_to_qq:
                    g.name_to_qq.move_to_end(sender_name)
                elif len(g.name_to_qq) >= cache_name_num:
                    g.name_to_qq.popitem(last=False)
                g.name_to_qq[sender_name] = str(sender_id)

    @filter.on_decorating_result(priority=15)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """发送消息前预处理：报错拦截 -> 假艾特解析 -> 智能文本清理 -> 智能引用。"""
        result = event.get_result()
        if not result or not result.chain:
            return

        chain = result.chain
        msg = result.get_plain_text()
        gid: str = event.get_group_id()
        g: GroupState = StateManager.get_group(gid)

        # 1. 拦截错误信息（不受 only_llm_result 限制）
        econf = self.conf.get("error", {}) or {}
        emode = econf.get("mode", "block")
        ekeywords = econf.get("keywords", []) or []
        if emode != "ignore" and msg:
            for word in ekeywords:
                if word and word in msg:
                    if emode == "forward":
                        await self._forward_error_to_admin(event, gid, word, msg)
                    elif emode == "block":
                        logger.info(f"[Duckput] 已阻止发送报错提示：{msg[:80]}")
                    result.chain.clear()
                    return

        # 2. 仅处理 LLM 消息
        if self.conf.get("only_llm_result", True) and not result.is_llm_result():
            return

        # 3. 解析假艾特
        if self.conf.get("parse_at", True):
            self._parse_ats(chain, g)

        # 4. 智能文本清理（支持多条规则、去壳替换、代码块保护，并清理空组件）
        cconf = self.conf.get("clean", {}) or {}
        threshold = int(cconf.get("text_threshold", 0))
        if threshold > 0:
            total_plain_len = sum(
                len(seg.text) for seg in chain if isinstance(seg, Plain) and seg.text
            )
            if 0 < total_plain_len < threshold:
                cleaned_chain: list[BaseMessageComponent] = []
                for seg in chain:
                    if isinstance(seg, Plain):
                        cleaned_text = self.cleaner.clean(seg.text)
                        if cleaned_text:
                            seg.text = cleaned_text
                            cleaned_chain.append(seg)
                    else:
                        cleaned_chain.append(seg)
                chain[:] = cleaned_chain

        # 5. 智能引用被顶的消息（仅 aiocqhttp 平台，实时检查框架引用设置）
        if event.get_platform_name() == "aiocqhttp":
            if self.conf.get("smart_reply", True) and not self._is_framework_quote_enabled(
                event.unified_msg_origin
            ):
                trigger_mid = event.message_obj.message_id
                if (
                    trigger_mid
                    and g.last_mid
                    and trigger_mid != g.last_mid
                    and not any(isinstance(item, Reply) for item in chain)
                ):
                    chain.insert(0, Reply(id=trigger_mid))
                    logger.debug("[Duckput] 已插入 Reply 组件")

    @filter.on_decorating_result(priority=-100)
    async def on_smart_split(self, event: AstrMessageEvent):
        """低优先级钩子：在所有其他插件完成文本修改后，自动接管框架的分段切分。"""
        sconf = self.conf.get("smart_split", {}) or {}
        if not sconf.get("enable", True):
            return

        if not self._hijack_ready:
            self._hijack_ready = _install_framework_split_hijack()
            if not self._hijack_ready:
                return

        result = event.get_result()
        if not result or not result.chain:
            return

        # 平台黑名单直接放行
        if event.get_platform_name() in _UNSUPPORTED_SEG_PLATFORMS:
            return

        # 读取当前会话对应的框架分段配置：只有框架开启了分段才接管
        try:
            cfg = self.context.get_config(event.unified_msg_origin)
        except Exception:
            cfg = self.context.get_config()

        seg_cfg = cfg.get("platform_settings", {}).get("segmented_reply", {})
        if not seg_cfg.get("enable", False):
            return

        # 遵循框架的 only_llm_result 判定
        fw_only_llm = seg_cfg.get("only_llm_result", True)
        if fw_only_llm and not result.is_model_result():
            return

        # 遵循框架的 words_count_threshold 判定
        try:
            words_threshold = int(seg_cfg.get("words_count_threshold", 150))
        except (TypeError, ValueError):
            words_threshold = 150

        new_chain: list[BaseMessageComponent] = []
        for comp in result.chain:
            if not isinstance(comp, Plain) or not comp.text:
                new_chain.append(comp)
                continue

            if words_threshold > 0 and len(comp.text) > words_threshold:
                new_chain.append(comp)
                continue

            pieces = self.splitter.split(comp.text)
            for piece in pieces:
                piece = piece.strip()
                if piece:
                    new_chain.append(Plain(piece))

        result.chain = new_chain
        # 通知紧随其后的 ResultDecorateStage 跳过自带正则切分，直接走后续 TTS/T2I/转发/延迟发送
        _duckput_skip_framework_split.set(True)

    async def _forward_error_to_admin(
        self,
        event: AstrMessageEvent,
        gid: str,
        word: str,
        msg: str,
    ) -> None:
        """安全地将拦截到的报错私聊转发给管理员，不再篡改 event.message_obj。"""
        admin_id = self._get_admin_id()
        if not admin_id:
            logger.warning("[Duckput] 未配置管理员ID，报错已拦截但无法通知")
            return

        sender = event.get_sender_name() or event.get_sender_id() or "未知"
        source = f"群{gid}" if gid else "私聊"
        notice = (
            f"[Duckput 报错通知]\n"
            f"来源: {source} | 用户: {sender}\n"
            f"触发词: {word}\n"
            f"原始内容: {msg[:200]}"
        )
        platform_id = event.get_platform_id()
        admin_umo = f"{platform_id}:FriendMessage:{admin_id}"
        try:
            await self.context.send_message(admin_umo, MessageChain([Plain(notice)]))
            logger.info(f"[Duckput] 已拦截报错并通知管理员: {word}")
        except Exception as e:
            logger.warning(f"[Duckput] 转发报错给管理员失败 ({admin_umo}): {e}")

    def _parse_ats(
        self,
        chain: list[BaseMessageComponent],
        gstate: GroupState,
    ) -> None:
        """解析文本中所有假艾特，替换为真实 At 组件。"""
        new_chain: list[BaseMessageComponent] = []

        for seg in chain:
            if not isinstance(seg, Plain) or not seg.text:
                new_chain.append(seg)
                continue

            text = seg.text
            last_end = 0
            found_any = False

            for m in self.at_regex.finditer(text):
                qq = (
                    m.group(1)  # [at:123]
                    or gstate.name_to_qq.get(m.group(2))  # [at:nick]
                    or m.group(3)  # @数字QQ
                    or gstate.name_to_qq.get(m.group(4))  # @昵称
                )
                if not qq:
                    matched = m.group(2) or m.group(4) or m.group(0)
                    logger.debug(f"[Duckput] 假艾特匹配到但无法解析QQ号: {matched}")
                    continue

                found_any = True
                before = text[last_end : m.start()]
                if before:
                    new_chain.append(Plain(before))
                new_chain.append(At(qq=str(qq)))
                last_end = m.end()
                logger.debug(f"[Duckput] 已解析假艾特: {m.group(0).strip()} -> At(qq={qq})")

            if found_any:
                remaining = text[last_end:]
                if remaining:
                    new_chain.append(Plain(remaining))
            else:
                new_chain.append(seg)

        chain[:] = new_chain
