"""
Telegram 机器人主控制器
"""

import asyncio
from contextlib import AsyncExitStack

from loguru import logger
from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from .config import Config
from .data_manager import DataManager
from .handlers import GroupHandler, HandlerManager
from .healthcheck import HEALTH_PATH
from .services.rule_bot_client_api import RuleBotClientAPIServer
from .update_processor import PerUserUpdateProcessor
from .utils.metrics import EXPORTER


class RuleBot:
    """Rule-Bot 主控制器"""

    def __init__(self, config: Config, data_manager: DataManager):
        self.config = config
        self.data_manager = data_manager
        self.app: Application | None = None
        self.handler_manager = None  # 延迟初始化
        self.group_handler = None  # 群组处理器
        self.rule_bot_client_api = None
        self._metrics_task = None
        self._heartbeat_task = None

    async def _heartbeat_loop(self):
        while True:
            try:
                HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
                HEALTH_PATH.touch()
            except OSError as exc:
                logger.warning("无法写入心跳文件，将自动重试: {}", type(exc).__name__)
            await asyncio.sleep(15)

    async def _error_handler(self, update, context):
        logger.error("Telegram 更新处理异常: {}", type(context.error).__name__)
        # Never replace a previous success page with an unverified failure.
        message = update.effective_message if isinstance(update, Update) else None
        if message:
            try:
                await message.reply_text(
                    "⚠️ 未能完成本次操作。如果刚才在添加规则，请先私聊我查询或查看 GitHub 记录，避免重复提交。"
                )
            except TelegramError as exc:
                logger.warning("发送操作提示失败: {}", type(exc).__name__)

    @staticmethod
    def _polling_error_handler(error):
        """Keep expected polling outages concise while PTB retries them."""
        logger.warning("Telegram 轮询暂时失败，将自动重试: {}", type(error).__name__)

    async def stop(self):
        """Stop ingress first, drain active handlers, then release their resources."""
        logger.info("正在停止机器人...")
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            self._heartbeat_task = None
        try:
            HEALTH_PATH.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("无法删除心跳文件: {}", type(exc).__name__)

        async with AsyncExitStack() as cleanup:
            if self._metrics_task:
                cleanup.push_async_callback(EXPORTER.stop)
            if self.handler_manager:
                cleanup.push_async_callback(self.handler_manager.stop)
            cleanup.push_async_callback(self.data_manager.close)
            if self.app:
                cleanup.push_async_callback(self.app.shutdown)
                if self.app.running:
                    cleanup.push_async_callback(self.app.stop)
            if self.rule_bot_client_api:
                cleanup.push_async_callback(self.rule_bot_client_api.stop)
            if self.app and self.app.updater and self.app.updater.running:
                cleanup.push_async_callback(self.app.updater.stop)
        logger.info("机器人已停止")

    async def start(self, stop_event: asyncio.Event | None = None):
        """启动机器人"""
        try:
            # 创建应用
            self.app = (
                Application.builder()
                .token(self.config.TELEGRAM_BOT_TOKEN)
                .concurrent_updates(PerUserUpdateProcessor(8))
                .build()
            )

            # 初始化处理器管理器（需要 app 实例）
            self.handler_manager = HandlerManager(
                self.config, self.data_manager, self.app
            )
            if (
                self.config.RULE_BOT_CLIENT_PRIVATE_API_ENABLED
                or self.config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED
            ):
                self.rule_bot_client_api = RuleBotClientAPIServer(
                    self.config,
                    self.handler_manager.submissions,
                    self.handler_manager.rule_bot_client_token_service,
                )

            # 初始化群组处理器
            self.group_handler = GroupHandler(self.config, self.handler_manager)

            # 注册处理器
            self._register_handlers()

            await self.app.initialize()
            await self.handler_manager.start()  # 显式启动服务（如 DNS Session）
            if self.rule_bot_client_api:
                await self.rule_bot_client_api.start()
            try:
                await self.app.bot.set_my_commands(self._build_bot_commands())
            except TelegramError as exc:
                logger.warning(
                    "Telegram 命令菜单更新失败，继续启动: {}", type(exc).__name__
                )
            await self.app.start()
            self._metrics_task = EXPORTER.start()
            await self.app.updater.start_polling(
                timeout=30,
                bootstrap_retries=5,
                allowed_updates=["message", "callback_query"],
                drop_pending_updates=False,
                error_callback=self._polling_error_handler,
            )
            logger.info("机器人已就绪，开始轮询")
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name="heartbeat"
            )
            await (stop_event or asyncio.Event()).wait()

        finally:
            await self.stop()

    @staticmethod
    def _build_bot_commands() -> list[BotCommand]:
        """Commands exposed in Telegram's native menu; omit unavailable dead ends."""
        return [
            BotCommand("start", "🏠 打开首页"),
            BotCommand("query", "🔍 查询域名状态"),
            BotCommand("add", "➕ 添加直连规则"),
            BotCommand("help", "⌨️ 查看常用命令和新手指南"),
            BotCommand("id", "🪪 查看 Telegram 用户 ID"),
            BotCommand("skip", "⏭️ 跳过填写说明，返回预览"),
            BotCommand("cancel", "↩️ 取消当前操作"),
        ]

    def _register_handlers(self):
        """注册所有处理器"""
        # 命令处理器
        private_only = filters.ChatType.PRIVATE
        self.app.add_handler(
            CommandHandler(
                "start", self.handler_manager.start_command, filters=private_only
            )
        )
        self.app.add_handler(
            CommandHandler(
                ["query", "add", "help", "id", "skip", "cancel", "delete"],
                self.handler_manager.command,
                filters=private_only,
            )
        )
        self.app.add_handler(
            MessageHandler(private_only & filters.COMMAND, self.handler_manager.command)
        )

        # 回调查询处理器
        self.app.add_handler(CallbackQueryHandler(self.handler_manager.handle_callback))

        # 群组消息处理器（处理群组中 @机器人 的消息）
        # 注意：需要在私聊消息处理器之前注册，使用 group 参数设置优先级
        if self.config.ALLOWED_GROUP_IDS:
            self.app.add_handler(
                MessageHandler(
                    filters.ChatType.GROUPS
                    & filters.TEXT
                    & ~filters.COMMAND
                    & filters.Entity("mention"),
                    self.group_handler.handle_group_message,
                ),
                group=0,
            )
            logger.info(
                "群组工作模式已启用，允许的群组数: {}",
                len(self.config.ALLOWED_GROUP_IDS),
            )

        # 私聊消息处理器（用于处理用户输入）
        self.app.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
                self.handler_manager.handle_message,
            )
        )
        self.app.add_error_handler(self._error_handler)

        logger.info("所有处理器注册完成")
