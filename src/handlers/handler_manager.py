"""Telegram command routing and service lifetime."""

from contextlib import AsyncExitStack
from functools import cached_property

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.helpers import escape_markdown

from ..config import Config
from ..data_manager import DataManager
from ..services.dns_service import DNSService
from ..services.domain_checker import DomainChecker
from ..services.geoip_service import GeoIPService
from ..services.github_service import GitHubService
from ..services.group_service import GroupService
from ..services.rule_bot_client_token_service import RuleBotClientTokenService
from ..services.submission_service import SubmissionService
from . import views
from .client_access import ClientAccess
from .conversation import Conversations
from .rule_flow import ACTIONS, RuleFlow
from .views import ADD, HOME, QUERY, Page


class HandlerManager:
    def __init__(self, config: Config, data_manager: DataManager, application=None):
        self.config = config
        self.data_manager = data_manager

        # 初始化服务
        self.dns_service = DNSService(
            config.DOH_SERVERS,
            config.NS_DOH_SERVERS,
            cache_size=config.DNS_CACHE_SIZE,
            cache_ttl=config.DNS_CACHE_TTL,
            ns_cache_size=config.NS_CACHE_SIZE,
            ns_cache_ttl=config.NS_CACHE_TTL,
            max_concurrency=config.DNS_MAX_CONCURRENCY,
            conn_limit=config.DNS_CONN_LIMIT,
            conn_limit_per_host=config.DNS_CONN_LIMIT_PER_HOST,
            timeout_total=config.DNS_TIMEOUT_TOTAL,
            timeout_connect=config.DNS_TIMEOUT_CONNECT,
        )
        self.geoip_service = GeoIPService(
            str(data_manager.geoip_file),
            str(data_manager.cn_ipv4_file),
            cache_size=config.GEOIP_CACHE_SIZE,
            cache_ttl=config.GEOIP_CACHE_TTL,
            baseline_geoip_file_path=str(data_manager.geoip_baseline_file),
            baseline_available=data_manager.baseline_available,
        )
        self.github_service = GitHubService(config)
        self.domain_checker = DomainChecker(self.dns_service, self.geoip_service)

        self.submissions = SubmissionService(
            config, data_manager, self.github_service, self.domain_checker
        )
        self.data_manager.register_update_callback(self._handle_data_update)

        # 群组服务（需要 bot 实例）
        self.group_service = None
        if application:
            self.group_service = GroupService(config, application.bot)
        self.rule_bot_client_token_service = None
        self.deferred_domains = self.submissions.deferred_domains
        if config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED:
            self.rule_bot_client_token_service = RuleBotClientTokenService(
                config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_DATABASE
                or (data_manager.data_dir / "rule_bot_client_tokens.sqlite3"),
                config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_SIGNING_KEY,
                config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_TTL_DAYS,
            )

        self.rules = RuleFlow(self.submissions, self.conversations, self.group_service)

    async def start(self):
        """启动服务"""
        if self.dns_service:
            await self.dns_service.start()
        if self.deferred_domains:
            self.deferred_domains.start()

    async def stop(self):
        """停止服务"""
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.github_service.aclose)
            cleanup.callback(self.geoip_service.close)
            cleanup.push_async_callback(self.dns_service.close)
            if self.deferred_domains:
                cleanup.push_async_callback(self.deferred_domains.stop)

    async def _handle_data_update(self, changes: dict[str, bool]) -> None:
        if not any(changes.get(key) for key in ("geoip", "geoip_baseline", "cn_ipv4")):
            return
        if not await self.geoip_service.reload_async(
            baseline_available=self.data_manager.baseline_available
        ):
            raise RuntimeError("GeoIP 数据重载失败")

    @cached_property
    def conversations(self) -> Conversations:
        return Conversations()

    @property
    def client(self) -> ClientAccess:
        return ClientAccess(
            self.config,
            self.rule_bot_client_token_service,
            self.group_service,
            self.conversations,
        )

    async def _perform_rule_bot_client_issue(self, query, user_id: int):
        await self.client.issue(query, user_id)

    @staticmethod
    def escape_markdown(text: str) -> str:
        return escape_markdown(str(text), version=1) if text else text

    async def check_group_membership(
        self,
        update: Update,
        *,
        force_refresh: bool = False,
        callback_answered: bool = False,
    ) -> bool:
        """检查用户群组成员身份"""
        if (
            not self.config.TELEGRAM_PRIVATE_CHAT_REQUIRE_GROUP
            or not self.group_service
        ):
            return True

        user_id = update.effective_user.id
        check_result = await self.group_service.check_user_in_group(
            user_id, force_refresh=force_refresh
        )

        if check_result is True:
            return True

        error_message = (
            self.group_service.get_join_group_message()
            if check_result is False
            else self.group_service.get_verification_error_message()
        )
        retry_keyboard = self.group_service.get_join_group_keyboard()
        if (
            self.config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED
            and not self.config.RULE_BOT_CLIENT_COMMUNITY_TOKEN_REQUIRE_GROUP
        ):
            retry_keyboard = InlineKeyboardMarkup(
                [
                    *retry_keyboard.inline_keyboard,
                    [views.CLIENT],
                ]
            )
        if update.callback_query:
            if not callback_answered:
                await update.callback_query.answer()
            await update.callback_query.edit_message_text(
                error_message,
                reply_markup=retry_keyboard,
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text(
                error_message,
                reply_markup=retry_keyboard,
                parse_mode="Markdown",
            )

        return False

    def is_update_context_allowed(self, update: Update) -> bool:
        """Allow private chats and explicitly configured group chats only."""
        chat = update.effective_chat
        if not chat:
            return False
        if chat.type == "private":
            return True
        if chat.type in ("group", "supergroup"):
            return chat.id in self.config.ALLOWED_GROUP_IDS
        return False

    def _build_main_menu_text(self, username: str) -> str:
        return views.menu_text(username, self.config.GITHUB_REPO)

    def _home(self, user) -> Page:
        self.conversations.reset(user.id)
        return Page(
            self._build_main_menu_text(user.first_name or user.username or "用户"),
            views.menu_keyboard(self.config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED),
        )

    async def _show_main_menu(self, query):
        await self._home(query.from_user).edit(query)

    async def _show_main_menu_message(self, message):
        await self._home(message.from_user).send(message)

    async def start_command(self, update: Update, context):
        if await self.check_group_membership(update):
            await self._show_main_menu_message(update.message)

    async def command(self, update: Update, context):
        if not await self.check_group_membership(update):
            return
        message, user = update.message, update.effective_user
        command = message.text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        if command == "/skip":
            await self.rules.note(message, self.conversations.current(user.id), None)
            return
        self.conversations.reset(user.id)
        if command in ("/query", "/add"):
            add = command == "/add"
            if context.args:
                await self.rules.input(message, " ".join(context.args), add=add)
                return
            page = self.rules.prompt(user.id, add)
        elif command == "/cancel":
            page = Page(
                "↩️ 已取消。想查其他域名，直接发给我就好。",
                views.menu_keyboard(self.config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED),
            )
        elif command == "/help":
            page = views.help_page(self.config)
        elif command == "/id":
            page = Page(
                f"🪪 <b>Telegram 用户 ID</b>\n<code>{user.id}</code>\n{views.display_name(user)}",
                InlineKeyboardMarkup([[HOME]]),
            )
        elif command == "/delete":
            page = Page(
                "ℹ️ 当前仅支持查询和添加直连规则。",
                InlineKeyboardMarkup([[QUERY, ADD], [HOME]]),
            )
        else:
            page = Page(
                "💡 没有找到这个命令。直接发送域名即可查询，或用 /help 查看帮助。",
                views.menu_keyboard(self.config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED),
            )
        await page.send(message)

    async def handle_message(self, update: Update, context):
        if await self.check_group_membership(update):
            await self.rules.input(update.message, update.message.text.strip())

    async def handle_callback(self, update: Update, context):
        query = update.callback_query
        if not self.is_update_context_allowed(update) or not isinstance(
            query.data, str
        ):
            await query.answer("ℹ️ 此操作不可用。", show_alert=True)
            return
        user_id = query.from_user.id
        action, _, token = query.data.partition("|")
        group = update.effective_chat.type != "private"
        try:
            if group:
                if action in ("force", "publish", "cancel"):
                    await self.rules.callback(query, action, token, group=True)
                else:
                    await query.answer("💡 请重新 @机器人并附上域名。", show_alert=True)
                return

            # Credential management has a separate membership requirement.
            if action.startswith("rule_bot_client_"):
                await query.answer()
                await self.client.handle(query, user_id, action, token)
                return

            retry = action == GroupService.MEMBERSHIP_RETRY_CALLBACK
            if action not in ACTIONS:
                await query.answer()
            if not await self.check_group_membership(
                update, force_refresh=retry, callback_answered=action not in ACTIONS
            ):
                return
            if action in ACTIONS:
                await self.rules.callback(query, action, token, group=False)
            elif action == "main_menu" or retry:
                await self._show_main_menu(query)
            elif action in ("add_direct_rule", "query_domain"):
                await self.rules.prompt(user_id, action == "add_direct_rule").edit(
                    query
                )
            elif action in ("guide", "help"):
                self.conversations.reset(user_id)
                page = (
                    views.guide_page()
                    if action == "guide"
                    else views.help_page(self.config)
                )
                await page.edit(query)
            else:
                await Page(
                    "⏳ 此按钮已过期，请从首页重新开始。",
                    InlineKeyboardMarkup([[HOME]]),
                ).edit(query)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
