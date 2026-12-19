"""Private queries, submission previews and administrator decisions."""

import asyncio
from dataclasses import replace
from html import escape

from loguru import logger
from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from ..services.submission_service import Decision, SubmissionService
from ..utils.domain_utils import (
    extract_second_level_domain_for_rules,
    is_cn_domain,
    normalize_domain,
)
from ..utils.input_safety import validate_single_line_text
from . import views
from .conversation import Conversations, Screen, Step
from .views import ADD, HOME, QUERY, Page, button

ACTIONS = {
    "details": (Step.RESULT,),
    "summary": (Step.RESULT,),
    "review": (Step.RESULT,),
    "note": (Step.PREVIEW,),
    "back": (Step.NOTE,),
    "clear": (Step.PREVIEW,),
    "publish": (Step.PREVIEW, Step.FORCE),
    "force": (Step.ADMIN,),
    "cancel": (Step.PREVIEW, Step.FORCE, Step.NOTE),
}


class RuleFlow:
    def __init__(
        self, submissions: SubmissionService, conversations: Conversations, groups
    ):
        self.service = submissions
        self.config = submissions.config
        self.screens = conversations
        self.groups = groups

    def prompt(self, user_id: int, add: bool) -> Page:
        remaining = self.service.quota.remaining(user_id, self.service.TELEGRAM_LIMIT)
        if add and not remaining:
            return self._limit_notice(user_id)
        self.screens.show(user_id, Screen(Step.ADD if add else Step.QUERY))
        return views.prompt(add, self.service.github.cached_rule_count(), remaining)

    def _limit_notice(self, user_id: int) -> Page:
        # Plain messages should immediately work as queries again.
        self.screens.reset(user_id)
        return Page(
            "⏳ 过去一小时的添加次数已用完。直接发域名给我，仍然可以查询。",
            InlineKeyboardMarkup([[QUERY, HOME]]),
        )

    def preview(self, screen: Screen, user, *, group_id: int | None = None) -> Page:
        screen = replace(screen, author=views.identity(user))
        if group_id is None:
            self.screens.show(user.id, screen)
        else:
            self.screens.group_button(group_id, user.id, screen)
        return views.preview(
            screen,
            self.config.GITHUB_REPO,
            group_id is None and bool(self.config.ANNOUNCEMENT_GROUP_ID),
        )

    async def input(self, message, text: str, *, add: bool | None = None) -> None:
        user = message.from_user
        current = self.screens.current(user.id)
        if add is None:
            if current and current.step == Step.NOTE:
                await self.note(message, current, text)
                return
            add = bool(current and current.step == Step.ADD)
        self.screens.show(user.id, Screen(Step.ADD if add else Step.QUERY))
        domain = normalize_domain(text)
        if not domain or len(text.split()) != 1:
            await Page(
                "💡 <b>没能识别这个域名</b>\n请检查拼写，一次只发一个域名或网址，比如 <code>shop.example.com</code>。",
                InlineKeyboardMarkup([[views.GUIDE, HOME]]),
            ).send(message)
            return
        if is_cn_domain(domain):
            await Page(
                f"✅ <b>.cn 域名默认直连</b>\n<code>{escape(domain)}</code>\n\n按当前规则，无需再添加。设备上的实际连接方式取决于本地配置。",
                InlineKeyboardMarkup([[QUERY, HOME]]),
            ).send(message)
            return

        # Only send a progress message for slow requests. The task group owns
        # the lookup when the update is cancelled or Telegram disconnects.
        progress = None
        async with asyncio.TaskGroup() as group:
            lookup = group.create_task(self.lookup(user, domain, add))
            done, _ = await asyncio.wait([lookup], timeout=0.7)
            if not done:
                try:
                    progress = await message.reply_text(f"🔍 正在检查 {domain}…")
                except TelegramError as exc:
                    logger.debug("发送检查进度失败: {}", type(exc).__name__)
        await lookup.result().deliver(message, progress)

    async def lookup(self, user, domain: str, add: bool) -> Page:
        remaining = self.service.quota.remaining(user.id, self.service.TELEGRAM_LIMIT)
        if not add:
            screen = views.query_screen(
                domain, *await self.service.query(domain), has_quota=remaining > 0
            )
            self.screens.show(user.id, screen)
            return views.result_page(screen)

        if not remaining:
            return self._limit_notice(user.id)
        target = extract_second_level_domain_for_rules(domain)
        if not target:
            return Page(
                "🔎 无法提取可注册域名，请检查拼写后重发。",
                InlineKeyboardMarkup([[HOME]]),
            )
        review = await self.service.review(target)
        if review.decision == Decision.READY:
            return self.preview(
                Screen(Step.PREVIEW, target, reason=review.message), user
            )

        rows = []
        if (
            review.decision == Decision.REJECTED
            and user.id in self.config.ADMIN_USER_IDS
        ):
            screen = self.screens.show(user.id, Screen(Step.ADMIN, target))
            rows.append([button("🛡️ 管理员添加…", f"force|{screen.token}")])
        rows.append([ADD, HOME])
        icon = {
            Decision.RULES: "✅",
            Decision.GEOSITE: "✅",
            Decision.REJECTED: "ℹ️",
            Decision.ERROR: "⚠️",
        }[review.decision]
        return Page(
            f"<code>{escape(target)}</code>\n\n{icon} {escape(review.message)}",
            InlineKeyboardMarkup(rows),
        )

    async def note(self, message, screen: Screen | None, text: str | None) -> None:
        if not screen or not screen.accepts(screen.token, Step.NOTE):
            if screen and screen.step == Step.NOTE:
                self.screens.reset(message.from_user.id)
            await Page(
                "💡 当前没有待填写的说明。请先检查要添加的域名。",
                InlineKeyboardMarkup([[ADD, HOME]]),
            ).send(message)
            return
        description = screen.description
        if text is not None:
            try:
                description = validate_single_line_text(text, 20)
                if not description:
                    raise ValueError
            except ValueError:
                await views.note_page(screen, invalid=True).send(message)
                return
        draft = Screen(Step.PREVIEW, screen.domain, description, screen.reason)
        await self.preview(draft, message.from_user).send(message)

    async def callback(self, query, action: str, token: str, group: bool) -> None:
        user = query.from_user
        chat = query.message.chat
        if group:
            screen = None
            if user.id in self.config.ADMIN_USER_IDS and action in (
                "force",
                "publish",
                "cancel",
            ):
                expected = Step.ADMIN if action == "force" else Step.FORCE
                screen = self.screens.group_action(chat.id, user.id, token, expected)
        else:
            screen = self.screens.current(user.id)
            if screen and not screen.accepts(token, *ACTIONS[action]):
                screen = None
        if not screen:
            await query.answer("⏳ 按钮已过期或不属于你，请重新开始。", show_alert=True)
            return
        await query.answer()

        if action in ("summary", "details"):
            await views.result_page(screen, detail=action == "details").edit(query)
        elif action == "review" and screen.can_add:
            self.screens.show(user.id, Screen(Step.ADD))
            page = await self.lookup(user, screen.domain, True)
            await page.edit(query)
        elif action == "note":
            draft = self.screens.show(
                user.id,
                Screen(Step.NOTE, screen.domain, screen.description, screen.reason),
            )
            await views.note_page(draft).edit(query)
        elif action in ("back", "clear"):
            draft = Screen(
                Step.PREVIEW,
                screen.domain,
                "" if action == "clear" else screen.description,
                screen.reason,
            )
            await self.preview(draft, user).edit(query)
        elif action == "force" and user.id in self.config.ADMIN_USER_IDS:
            draft = Screen(Step.FORCE, screen.domain)
            page = self.preview(draft, user, group_id=chat.id if group else None)
            await page.edit(query)
        elif action == "cancel":
            if not group:
                self.screens.reset(user.id)
            await Page(
                "↩️ 已取消，未提交规则。",
                None if group else InlineKeyboardMarkup([[QUERY, ADD], [HOME]]),
            ).edit(query)
        elif action == "publish":
            # The per-user processor serializes callbacks. Consume before the
            # first write and never restore a button after an uncertain result.
            if not group:
                self.screens.reset(user.id)
            await self.publish(query, screen, group)

    async def publish(self, query, screen: Screen, group: bool) -> None:
        user = query.from_user
        # Removing a username may expose a real name. Never publish a new
        # identity on the strength of a previous preview.
        if screen.author != views.identity(user):
            draft = Screen(
                screen.step, screen.domain, screen.description, screen.reason
            )
            page = self.preview(
                draft, user, group_id=query.message.chat.id if group else None
            )
            await Page("⚠️ 署名已变化，请重新确认。\n\n" + page.text, page.markup).edit(
                query
            )
            return
        await query.edit_message_text(f"⏳ 正在核对并提交 {screen.domain}…")
        result = await self.service.check_and_add_domain_auto(
            screen.domain,
            screen.author,
            screen.description,
            user_id=user.id,
            force_add=screen.step == Step.FORCE,
        )
        try:
            await views.outcome(screen.domain, result, group=group).deliver(
                query.message, query.message
            )
        finally:
            if not group and result["action"] == "added" and self.groups:
                await self.groups.announce_rule_submission(
                    screen.domain,
                    result["commit_sha"],
                    result["commit_url"],
                    user_name=screen.author,
                )
