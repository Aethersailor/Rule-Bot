"""Compact Telegram pages. Dynamic fields are escaped at the HTML boundary."""

from dataclasses import dataclass
from html import escape

from loguru import logger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from ..services.submission_service import SubmissionResult
from ..utils.input_safety import sanitize_identity
from .conversation import Screen, Step


def button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=action)


HOME = button("返回首页", "main_menu")
QUERY = button("查询域名", "query_domain")
ADD = button("添加直连", "add_direct_rule")
CLIENT = button("客户端接入", "rule_bot_client_access")
HELP = button("使用帮助", "help")


@dataclass(frozen=True, slots=True)
class Page:
    text: str
    markup: InlineKeyboardMarkup | None = None

    def options(self) -> dict:
        return {
            "parse_mode": "HTML",
            "reply_markup": self.markup,
            "disable_web_page_preview": True,
        }

    async def send(self, message):
        return await message.reply_text(self.text, **self.options())

    async def edit(self, query):
        return await query.edit_message_text(self.text, **self.options())

    async def deliver(self, message, previous=None) -> None:
        """A failed edit must never cause a completed write to run again."""
        if previous is not None:
            try:
                await previous.edit_text(self.text, **self.options())
                return
            except TelegramError as exc:
                if (
                    isinstance(exc, BadRequest)
                    and "message is not modified" in str(exc).lower()
                ):
                    return
                logger.warning("无法编辑结果，改发新消息: {}", type(exc).__name__)
        await self.send(message)


def identity(user) -> str:
    return sanitize_identity(user.username or user.first_name or str(user.id))


def display_name(user) -> str:
    return ("@" if user.username else "") + escape(identity(user))


def menu_text(name: str, repo: str) -> str:
    name = escape(" ".join(name.split()))
    repo = escape(repo.strip())
    return (
        f"👋 <b>欢迎使用 Rule-Bot，{name}！</b>\n\n"
        "<b>查询直连状态</b>\n直接发送域名或网址，例如 <code>example.com</code>。\n\n"
        "<b>添加直连规则</b>\n先检查域名，等你确认后再公开提交。\n\n"
        f'<b>规则仓库</b>  <a href="https://github.com/{repo}">{repo}</a>'
    )


def menu_keyboard(community: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[QUERY, ADD], [CLIENT, HELP] if community else [HELP]])


def help_page(config) -> Page:
    text = (
        "<b>使用帮助</b>\n\n"
        "直接发送域名或网址即可查询。也可以在命令后加上域名。\n\n"
        "<code>/query example.com</code>  查看规则和网络归属\n"
        "<code>/add example.com</code>  预览要公开的规则\n\n"
        "添加时可以填写说明。发送说明只会更新预览，点「确认公开提交」才会写入 GitHub。\n\n"
        "/skip  跳过说明，返回预览\n"
        "/cancel  放弃当前操作\n"
        "/id  查看账号 ID\n"
        "/start  返回首页"
    )
    rows = [[QUERY, ADD]]
    if config.ALLOWED_GROUP_IDS:
        text += "\n\n<b>已授权群聊</b>\n@机器人 并附上域名，符合条件时会直接公开提交。"
    if config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED:
        rows.append([CLIENT])
    return Page(text, InlineKeyboardMarkup([*rows, [HOME]]))


def prompt(add: bool, count: int | None, remaining: int) -> Page:
    if add:
        if remaining == 0:
            return Page(
                "过去一小时的添加次数已用完，仍可查询域名。",
                InlineKeyboardMarkup([[QUERY, HOME]]),
            )
        text = (
            "<b>添加直连规则</b>\n\n发送一个域名或网址，例如 <code>www.example.com</code>。\n"
            "我会检查主域名 <code>example.com</code>，并在提交前展示最终规则。\n\n"
            f"本小时还可添加 {remaining} 条。"
        )
    else:
        text = (
            "<b>查询直连状态</b>\n\n发送一个域名或网址，例如 <code>example.com</code>。\n"
            "我会检查规则库、GeoSite 和网络归属。查询不会修改规则。"
        )
        if count is not None:
            text += f"\n\n规则库现有 {count:,} 条直连规则。"
    return Page(text, InlineKeyboardMarkup([[QUERY if add else ADD, HOME]]))


def query_screen(domain: str, rules: dict, geosite: bool | None, info: dict) -> Screen:
    existing = rules.get("exists")
    unavailable = bool(rules.get("error")) or existing is None
    matches = rules.get("matches", [])
    target = info.get("second_level_domain")
    failed = "error" in info or info.get("lookup_status") != "ok"
    signals = [
        label
        for field, label in (
            ("domain_china_status", "域名 IP"),
            ("second_level_china_status", "主域名 IP"),
            ("ns_china_status", "NS 服务器"),
        )
        if info.get(field)
    ]
    can_add = False
    if existing or geosite:
        title = "✅ 已有直连规则覆盖"
    elif unavailable or geosite is None:
        title = "暂时无法完整核对规则"
    elif failed:
        title = {
            "nxdomain": "域名不存在",
            "empty_dns": "没有可用的地址记录",
        }.get(info.get("error_code"), "暂时无法判断网络归属")
    elif not target:
        title = "无法提取可注册域名"
    elif signals:
        title = "可以继续检查直连条件"
        can_add = True
    else:
        title = "暂不建议添加直连规则"

    def status(value):
        if value is None:
            return "暂不可用"
        return "已覆盖" if value else "未收录"

    lines = [
        f"<b>{title}</b>",
        f"<code>{escape(domain)}</code>",
        "",
        f"GitHub 规则　{status(None if unavailable else existing)}",
        f"GeoSite CN　{status(geosite)}",
    ]
    if failed:
        lines.append("网络归属　暂无结论")
    elif signals:
        lines.append("中国大陆归属　" + "、".join(signals))
    else:
        lines.append("网络归属　未达到直连条件")
    if can_add:
        lines.extend(["", f"添加前将单独核对主域名 <code>{escape(target)}</code>。"])

    details = ["<b>查询详情</b>", f"<code>{escape(domain)}</code>"]
    if target and target != domain:
        details.append(f"主域名　<code>{escape(target)}</code>")
    if matches:
        details.extend(["", "<b>命中规则</b>"])
        for match in matches[:3]:
            details.append(
                f"第 {match['line']} 行　<code>{escape(match['rule'][:280])}</code>"
            )
    if info.get("details"):
        details.extend(["", "<b>解析与归属</b>"])
        details.extend(escape(str(item)[:180]) for item in info["details"][:8])
    if info.get("ns_unavailable"):
        details.extend(["", "NS 归属　暂不可用"])
    elif info.get("ns_servers"):
        details.extend(
            [
                "",
                f"通过严格归属检查的 NS　{info.get('ns_china_hosts', 0)} / {len(info['ns_servers'])}",
            ]
        )
    if failed:
        details.extend(["", "未能取得完整的网络归属数据。"])
    return Screen(
        Step.RESULT,
        domain,
        summary="\n".join(lines),
        details="\n".join(details),
        can_add=can_add,
    )


def result_page(screen: Screen, detail: bool = False) -> Page:
    rows = []
    if screen.can_add:
        rows.append([button("检查并预览直连规则", f"review|{screen.token}")])
    toggle = (
        button("返回摘要", f"summary|{screen.token}")
        if detail
        else button("查看详情", f"details|{screen.token}")
    )
    rows.extend([[toggle], [button("查询其他域名", "query_domain"), HOME]])
    return Page(
        screen.details if detail else screen.summary, InlineKeyboardMarkup(rows)
    )


def preview(screen: Screen, repo: str, announce: bool = False) -> Page:
    force = screen.step == Step.FORCE
    lines = [
        "<b>确认管理员添加</b>" if force else "<b>提交前预览</b>",
        "",
        f"<code>DOMAIN-SUFFIX,{escape(screen.domain)}</code>",
        "这条规则覆盖主域名和所有子域名。",
        "",
        "仅跳过归属地限制。域名仍需能解析，且不能已被规则覆盖。"
        if force
        else escape(screen.reason),
        "",
        f"公开仓库　{escape(repo)}",
        f"提交者　{escape(screen.author)}",
    ]
    if screen.description:
        lines.append(f"公开说明　{escape(screen.description)}")
    lines.extend(["", "规则、署名、时间和填写的说明会保留在 GitHub 提交历史中。"])
    if announce:
        lines.append("提交成功后还会在群组播报。")
    rows = [[button("确认公开提交", f"publish|{screen.token}")]]
    if not force:
        note = [
            button(
                "修改说明" if screen.description else "填写说明（可选）",
                f"note|{screen.token}",
            )
        ]
        if screen.description:
            note.append(button("移除说明", f"clear|{screen.token}"))
        rows.append(note)
    rows.append([button("取消", f"cancel|{screen.token}")])
    return Page("\n".join(lines), InlineKeyboardMarkup(rows))


def note_page(screen: Screen, invalid: bool = False) -> Page:
    text = ("<b>请重新填写说明</b>" if invalid else "<b>填写公开说明</b>") + (
        f"\n<code>{escape(screen.domain)}</code>\n\n"
        "发送一行文字，最多 20 个字符。请勿填写个人或敏感信息。\n"
        "发送后将返回预览，等待你确认。"
    )
    return Page(
        text,
        InlineKeyboardMarkup(
            [
                [
                    button("返回预览", f"back|{screen.token}"),
                    button("取消", f"cancel|{screen.token}"),
                ]
            ]
        ),
    )


def outcome(
    domain: str, result: SubmissionResult, *, group: bool, admin_action: str = ""
) -> Page:
    rows = []
    action = result["action"]
    uncertain = result.get("submission_uncertain")
    if action == "added":
        text = (
            f"✅ <b>直连规则已添加</b>\n<code>DOMAIN-SUFFIX,{escape(domain)}</code>"
            f"\n\n本小时还可添加 {result['rate_limit_remaining']} 条。"
        )
        if result.get("commit_url"):
            rows.append(
                [InlineKeyboardButton("查看 GitHub 提交", url=result["commit_url"])]
            )
    else:
        title = {"exists": "已覆盖，无需添加", "rejected": "未通过直连检查"}.get(
            action, "暂时无法确认提交结果" if uncertain else "未能添加直连规则"
        )
        text = f"<b>{title}</b>\n<code>{escape(domain)}</code>\n\n{escape(result['message'])}"
        if admin_action:
            rows.append([button("管理员添加…", admin_action)])
    if not group:
        rows.append(
            [QUERY if uncertain else button("添加其他域名", "add_direct_rule"), HOME]
        )
    return Page(text, InlineKeyboardMarkup(rows) if rows else None)
