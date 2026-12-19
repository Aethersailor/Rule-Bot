"""Trusted groups use automatic admission and explicit admin overrides."""

from telegram import Message, Update

from ..config import Config
from ..utils.domain_utils import extract_second_level_domain, is_cn_domain
from ..utils.text_extractor import extract_first_valid_domain, remove_bot_mention
from . import views
from .conversation import Screen, Step


class GroupHandler:
    def __init__(self, config: Config, handler_manager):
        self.config = config
        self.handler_manager = handler_manager

    def _escape_detail(self, value: object) -> str:
        return self.handler_manager.escape_markdown(" ".join(str(value).split()))

    @staticmethod
    def _extract_domain(message: Message, bot_username: str) -> str | None:
        text = remove_bot_mention(message.text, bot_username)
        hostname = extract_first_valid_domain(text)
        if not hostname and message.reply_to_message:
            hostname = extract_first_valid_domain(message.reply_to_message.text or "")
        return hostname

    async def handle_group_message(self, update: Update, context):
        message, chat, user = (
            update.effective_message,
            update.effective_chat,
            update.effective_user,
        )
        if not (message and message.text and chat and user):
            return
        if (
            chat.type not in ("group", "supergroup")
            or chat.id not in self.config.ALLOWED_GROUP_IDS
        ):
            return
        username = context.bot.username
        if not any(
            entity.type == "mention"
            and message.parse_entity(entity).lower() == f"@{username.lower()}"
            for entity in message.entities
        ):
            return

        hostname = self._extract_domain(message, username)
        if hostname and is_cn_domain(hostname):
            await message.reply_text(
                f"✅ 按当前规则，{hostname} 属于 .cn 域名，默认直连，无需添加。"
            )
            return
        domain = extract_second_level_domain(hostname) if hostname else None
        if not domain:
            await message.reply_text(
                "🔍 只想查询？请私聊我，直接发送域名。\n\n"
                "⚠️ 本群用于添加规则。检查通过后，规则和你的署名会自动公开到 GitHub，无需再次确认。\n\n"
                f"确定要添加时，发送 @{username} 加上域名，或回复含域名的消息并 @{username}。"
            )
            return
        service = self.handler_manager.submissions
        if not service.quota.remaining(user.id, service.TELEGRAM_LIMIT):
            await message.reply_text("⏳ 过去一小时的添加次数已用完，请稍后再试。")
            return
        progress = await views.Page(
            f"🔍 <b>正在检查</b>　<code>{domain}</code>\n通过后将自动公开提交，署名 {views.display_name(user)}。"
        ).send(message)
        result = await service.check_and_add_domain_auto(
            domain, views.identity(user), user_id=user.id
        )
        action = ""
        if result["action"] == "rejected" and user.id in self.config.ADMIN_USER_IDS:
            token = self.handler_manager.conversations.group_button(
                chat.id, user.id, Screen(Step.ADMIN, domain)
            )
            action = f"force|{token}"
        await views.outcome(domain, result, group=True, admin_action=action).deliver(
            message, progress
        )
