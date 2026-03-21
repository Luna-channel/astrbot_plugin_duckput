import re
from collections import OrderedDict

import emoji
from pydantic import BaseModel, Field

from astrbot import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import (
    At,
    BaseMessageComponent,
    Plain,
    Reply,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent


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


@register("astrbot_plugin_duckput", "Luna-channel", "输出优化鸭鸭魔改版", "1.0")
class BetterIOPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        # bot管理员(仅取第一位)
        admins_id: list[str] = context.get_config().get("admins_id", [])
        self.admin_id: str | None = admins_id[0] if admins_id else None
        # 检测框架的引用回复设置，避免 smart_reply 与框架冲突
        platform_settings = context.get_config().get("platform_settings", {})
        self._framework_quote = platform_settings.get("reply_with_quote", False)
        if self._framework_quote and config.get("smart_reply", False):
            logger.info("[OutputPro] 框架已开启引用回复，smart_reply 自动让步")
        # 假艾特正则（无 ^ 锚点，匹配文本中任意位置）
        self.at_regex = re.compile(
            r"(?:"
            r"\[at[:：]\s*(\d+)\]"  # [at:123]
            r"|\[at[:：]\s*([^\]]+)\]"  # [at:nick]
            r"|@(\d{5,12})"  # @123456
            r"|@([\u4e00-\u9fa5\w-]{2,20})"  # @昵称
            r")\s*",
            re.IGNORECASE,
        )

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_message(self, event: AstrMessageEvent):
        """接收消息后的处理"""
        gid: str = event.get_group_id()
        g: GroupState = StateManager.get_group(gid)
        g.last_mid = event.message_obj.message_id

        # 缓存 "昵称 -> QQ", 为解析假艾特提供映射
        if self.conf["parse_at"]:
            cache_name_num = 100
            sender_id = event.get_sender_id()
            sender_name = event.get_sender_name()
            if len(g.name_to_qq) >= cache_name_num:
                g.name_to_qq.popitem(last=False)  # FIFO 头删
            g.name_to_qq[sender_name] = sender_id

    @filter.on_decorating_result(priority=15)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """发送消息前的预处理"""
        # 过滤空消息
        result = event.get_result()
        if not result:
            return
        chain = result.chain
        if not chain:
            return

        msg = result.get_plain_text()
        gid: str = event.get_group_id()
        g: GroupState = StateManager.get_group(gid)

        # 拦截错误信息
        econf = self.conf["error"]
        emode = econf["mode"]
        if emode != "ignore":
            for word in econf["keywords"]:
                if word in msg:
                    if emode == "forward":
                        if self.admin_id:
                            # 构造带上下文的通知消息
                            sender = event.get_sender_name() or event.get_sender_id() or "未知"
                            notice = (
                                f"[Duckput 报错通知]\n"
                                f"来源: 群{gid} | 用户{sender}\n"
                                f"触发词: {word}\n"
                                f"原始内容: {msg[:200]}"
                            )
                            event.set_result(event.plain_result(notice))
                            event.message_obj.group_id = ""
                            event.message_obj.sender.user_id = self.admin_id
                            logger.info(f"已拦截报错并通知管理员: {word}")
                        else:
                            event.set_result(event.plain_result(""))
                            logger.warning("未配置管理员ID，报错已拦截但无法通知")
                        return
                    elif emode == "block":
                        event.set_result(event.plain_result(""))
                        logger.info(f"已阻止发送报错提示：{msg[:80]}")
                        return

        # 仅处理LLM消息
        if self.conf["only_llm_result"] and not result.is_llm_result():
            return

        # 解析 At 消息
        if self.conf["parse_at"]:
            self._parse_ats(chain, g)

        # 清洗文本消息
        cconf = self.conf["clean"]
        threshold = cconf["text_threshold"]
        if threshold > 0:
            pattern_str = cconf.get("cleanup_pattern", "")
            cleanup_emoji = cconf.get("cleanup_emoji", True)
            for seg in chain:
                if isinstance(seg, Plain) and seg.text and len(seg.text) < threshold:
                    if pattern_str:
                        try:
                            seg.text = re.sub(pattern_str, "", seg.text)
                        except re.error as e:
                            logger.warning(f"文本清理正则无效: {e}")
                    if cleanup_emoji:
                        seg.text = emoji.replace_emoji(seg.text, replace="")

        if event.get_platform_name() == "aiocqhttp":
            # 引用被顶的消息（仅aiocqhttp平台，框架开了引用回复则自动跳过）
            if self.conf["smart_reply"] and not self._framework_quote:
                trigger_mid = event.message_obj.message_id

                if (
                    not any(isinstance(item, Reply) for item in chain)
                    and trigger_mid != g.last_mid
                ):
                    chain.insert(0, Reply(id=trigger_mid))
                    logger.debug("已插入Reply组件")

    def _parse_ats(
        self, chain: list[BaseMessageComponent], gstate: GroupState
    ) -> None:
        """解析文本中所有假艾特，替换为真实 At 组件。
        支持文本中任意位置、多个假艾特。
        """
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
                    logger.debug(f"假艾特匹配到但无法解析QQ号: {matched}")
                    continue

                found_any = True
                before = text[last_end : m.start()]
                if before:
                    new_chain.append(Plain(before))
                new_chain.append(At(qq=qq))
                last_end = m.end()
                logger.debug(f"已解析假艾特: {m.group(0).strip()} -> At(qq={qq})")

            if found_any:
                remaining = text[last_end:]
                if remaining:
                    new_chain.append(Plain(remaining))
            else:
                new_chain.append(seg)

        chain[:] = new_chain
