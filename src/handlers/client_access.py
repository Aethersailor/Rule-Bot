"""Community credentials have an independent membership and consent policy."""

from datetime import datetime, timezone
from html import escape
from time import time

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .conversation import Conversations, Screen, Step
from .views import HOME, Page, button

ACCESS = "rule_bot_client_access"
PRIVACY = "rule_bot_client_privacy"
ISSUE = "rule_bot_client_issue"
BACK = button("↩️ 返回接入页", ACCESS)
NOTICE_URL = "https://github.com/Aethersailor/Rule-Bot/blob/master/PRIVACY.md"
DECISIONS = {
    "rule_bot_client_issue_confirm": Step.REISSUE,
    "rule_bot_client_revoke_confirm": Step.REVOKE,
    "rule_bot_client_privacy_withdraw_confirm": Step.WITHDRAW,
}


def _date(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


def _copy(label: str, value: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(f"📋 {label}", copy_text=CopyTextButton(text=value))


class ClientAccess:
    def __init__(self, config, service, groups, conversations: Conversations):
        self.config = config
        self.service = service
        self.groups = groups
        self.conversations = conversations

    @property
    def endpoint(self) -> str:
        return (
            self.config.RULE_BOT_CLIENT_COMMUNITY_API_BASE_URL
            + self.config.RULE_BOT_CLIENT_COMMUNITY_API_PATH
        )

    async def handle(self, query, user_id: int, action: str, token: str) -> None:
        if action == "rule_bot_client_delete_credential":
            await query.message.delete()
            return
        if not self.service:
            await Page("ℹ️ 当前未开放客户端接入。", InlineKeyboardMarkup([[HOME]])).edit(
                query
            )
            return

        if action in DECISIONS:
            screen = self.conversations.current(user_id)
            if not screen or not screen.accepts(token, DECISIONS[action]):
                await Page(
                    "⏳ 确认已过期，请查看当前凭据状态。",
                    InlineKeyboardMarkup([[BACK]]),
                ).edit(query)
                return
            self.conversations.reset(user_id)
            if screen.step == Step.REISSUE:
                await self.issue(query, user_id)
            elif screen.step == Step.REVOKE:
                await self.service.revoke(user_id)
                await self.access(query, user_id, "✅ 已吊销 Token。")
            else:
                await self.service.withdraw_consent(user_id)
                await self.access(query, user_id, "✅ 已撤回同意并停用当前 Token。")
            return

        self.conversations.reset(user_id)
        if action == PRIVACY:
            await self.privacy(query, user_id)
        elif action == "rule_bot_client_privacy_accept":
            await self.service.consent(user_id)
            await self.access(query, user_id)
        elif action == "rule_bot_client_privacy_withdraw":
            await self.confirm(query, user_id, Step.WITHDRAW, "撤回同意并吊销 Token")
        elif action in (ISSUE, "rule_bot_client_revoke"):
            status, consented = await self.service.account(user_id)
            active = self.active(status)
            if action == "rule_bot_client_revoke":
                if active:
                    await self.confirm(query, user_id, Step.REVOKE, "吊销 Token")
                else:
                    await self.access(query, user_id)
            elif not consented:
                await self.privacy(query, user_id)
            elif active:
                await self.confirm(query, user_id, Step.REISSUE, "重新签发 Token")
            else:
                await self.issue(query, user_id)
        else:
            await self.access(query, user_id)

    @staticmethod
    def active(status: dict | None) -> bool:
        return bool(status and status["enabled"] and status["expires_at"] > time())

    async def access(self, query, user_id: int, notice: str = "") -> None:
        status, consented = await self.service.account(user_id)
        active = self.active(status)
        lines = ["🔌 <b>Rule-Bot Client 接入</b>", ""]
        if notice:
            lines.extend([notice, ""])
        if not active:
            lines.extend(
                [
                    "只在这里查域名或添加规则？直接回首页就好，不用申请 Token。",
                    "",
                    "如果你已安装 Rule-Bot Client，Token 是让它自动提交候选域名的个人密钥。",
                    "",
                ]
            )
        rows = []
        if active:
            lines.append(
                "✅ Token 有效" if consented else "⏸️ Token 已暂停，请确认新版隐私说明。"
            )
            lines.append(f"📅 到期时间　{_date(status['expires_at'])}")
            if len(self.endpoint) <= 256:
                rows.append([_copy("复制接口地址", self.endpoint)])
            else:
                lines.append(f"<code>{escape(self.endpoint)}</code>")
        else:
            lines.append("🔑 尚无有效 Token。")
        lines.extend(
            [
                "",
                "客户端提交的域名通过检查后会自动写入公开的 GitHub 仓库，无需逐条确认。",
            ]
        )
        if self.config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_REQUIRE_GROUP:
            lines.append("申请和重新签发前需要验证群成员身份。")
        if consented:
            rows.append(
                [button("🔄 重新签发 Token" if active else "🔑 申请 Token", ISSUE)]
            )
        else:
            lines.append("申请前请先阅读并同意隐私说明。")
        rows.append([button("🛡️ 隐私说明" if consented else "🛡️ 阅读隐私说明", PRIVACY)])
        if active:
            rows.append([button("🚫 吊销 Token", "rule_bot_client_revoke")])
        rows.append([HOME])
        await Page("\n".join(lines), InlineKeyboardMarkup(rows)).edit(query)

    async def privacy(self, query, user_id: int) -> None:
        consented = await self.service.has_current_consent(user_id)
        text = (
            "🛡️ <b>客户端隐私说明</b>\n\n"
            "客户端默认只发送去重后的可注册域名，排除 .cn 和本地排除项。不会主动发送网页内容、网址路径、查询参数或访问次数。\n\n"
            "Token 与 Telegram 账号关联，用于限流、续签和吊销。启用入群要求时，签发前会验证群成员身份。\n\n"
            "通过检查的域名会公开写入 GitHub，不附带你的 Telegram 身份。暂时无法解析的域名可能进入重试队列。\n\n"
            "代理或 CDN 可能处理 IP、时间和请求信息。第三方客户端的行为可能不同。\n\n"
            + ("✅ 你已同意当前说明。" if consented else "ℹ️ 你尚未同意当前说明。")
        )
        consent = (
            button("🚫 撤回同意并吊销 Token", "rule_bot_client_privacy_withdraw")
            if consented
            else button("✅ 同意隐私说明", "rule_bot_client_privacy_accept")
        )
        await Page(
            text,
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("📖 完整隐私说明", url=NOTICE_URL)],
                    [consent],
                    [BACK],
                ]
            ),
        ).edit(query)

    async def confirm(self, query, user_id: int, step: Step, label: str) -> None:
        screen = self.conversations.show(user_id, Screen(step))
        action = next(key for key, value in DECISIONS.items() if value == step)
        icon = "🔄" if step == Step.REISSUE else "🚫"
        await Page(
            f"⚠️ <b>确认{label}？</b>\n\n当前 Token 会立即失效。使用它的客户端将停止提交，已有的公开规则会保留。",
            InlineKeyboardMarkup(
                [
                    [button(f"{icon} 确认{label}", f"{action}|{screen.token}")],
                    [button("↩️ 取消", ACCESS)],
                ]
            ),
        ).edit(query)

    async def issue(self, query, user_id: int) -> None:
        if self.config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_REQUIRE_GROUP:
            member = await self.groups.check_user_in_group(user_id, force_refresh=True)
            if member is not True:
                await query.edit_message_text(
                    self.groups.get_join_group_message()
                    if member is False
                    else self.groups.get_verification_error_message(),
                    reply_markup=self.groups.get_join_group_keyboard(
                        retry_callback=ISSUE
                    ),
                    parse_mode="Markdown",
                )
                return
        try:
            issued = await self.service.issue(user_id)
        except PermissionError:
            await self.privacy(query, user_id)
            return
        token = issued["token"]
        copies = [_copy("复制 Token", token)]
        if len(self.endpoint) <= 256:
            copies.append(_copy("复制接口地址", self.endpoint))
        credentials = Page(
            "🔐 <b>请保存客户端凭据</b>\n只显示一次，请勿转发。\n\n"
            f"🔗 接口地址\n<code>{escape(self.endpoint)}</code>\n\n"
            f"🔑 个人 Token\n<code>{escape(token)}</code>\n\n"
            f"📅 到期时间　{_date(issued['expires_at'])}\n删除消息不会吊销 Token。",
            InlineKeyboardMarkup(
                [
                    copies,
                    [button("🗑️ 删除凭据消息", "rule_bot_client_delete_credential")],
                ]
            ),
        )
        try:
            await credentials.send(query.message)
        except TelegramError:
            await self.access(
                query,
                user_id,
                "⚠️ Token 已签发，但无法确认消息送达。若没有收到，请重新签发。",
            )
            return
        await self.access(query, user_id)
