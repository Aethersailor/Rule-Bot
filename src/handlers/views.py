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


HOME = button("🏠 返回首页", "main_menu")
QUERY = button("🔍 查询域名", "query_domain")
ADD = button("➕ 添加直连", "add_direct_rule")
CLIENT = button("🔌 客户端接入（可选）", "rule_bot_client_access")
GUIDE = button("🧭 新手指南", "guide")
HELP = button("⌨️ 常用命令", "help")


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
        "我能帮你查网站有没有直连规则。直连就是访问网站时不走代理。\n\n"
        "🔍 <b>第一次用，先查一查</b>\n"
        "直接发一个域名给我，比如 <code>example.com</code>。查询不会修改规则。\n\n"
        "➕ <b>想补充规则？</b>\n"
        "点「添加直连」发来域名。我会先检查，等你确认后再把规则和署名公开到 GitHub。\n\n"
        f'📂 <b>规则仓库</b>  <a href="https://github.com/{repo}">{repo}</a>'
    )


def menu_keyboard(community: bool) -> InlineKeyboardMarkup:
    rows = [[QUERY, ADD], [GUIDE, HELP]]
    if community:
        rows.append([CLIENT])
    return InlineKeyboardMarkup(rows)


def guide_page() -> Page:
    text = (
        "🧭 <b>新手指南</b>\n"
        "在这里发消息就能查，不用安装客户端，也不用申请 Token。\n\n"
        "🔍 <b>发什么？</b>\n"
        "假如你在访问 <code>https://shop.example.com/cart</code>，"
        "只发 <code>shop.example.com</code> 就够了。请别发带登录信息的链接。\n\n"
        "📖 <b>怎么看结果？</b>\n"
        "✅ 已有规则覆盖，无需重复添加。\n"
        "💡 可以继续检查时，点「检查并预览」看看要加哪条规则。\n"
        "ℹ️ 暂不建议添加时，点「查看详情」了解原因。\n\n"
        "📋 <b>为什么要看预览？</b>\n"
        "如果提交的是主域名 <code>example.com</code>，"
        "那么 <code>shop.example.com</code> 和 <code>mail.example.com</code> 都会匹配这条规则。"
        "如果只想让其中一个直连，请点「取消」。\n\n"
        "📱 机器人查的是规则库。你的设备是否直连，还取决于本地配置和规则顺序。"
    )
    return Page(text, InlineKeyboardMarkup([[QUERY, ADD], [HELP, HOME]]))


def help_page(config) -> Page:
    text = (
        "⌨️ <b>常用命令</b>\n\n"
        "直接发送域名即可查询。也可以在命令后加上域名。\n\n"
        "🔍 <code>/query example.com</code>  查看规则和网络归属\n"
        "➕ <code>/add example.com</code>  预览要公开的规则\n\n"
        "💡 填写说明只会更新预览，点「确认公开提交」才会写入 GitHub。\n\n"
        "/skip  跳过说明，返回预览\n"
        "/cancel  放弃当前操作\n"
        "/id  查看账号 ID\n"
        "/start  返回首页\n"
        "/help  查看常用命令"
    )
    rows = [[QUERY, ADD]]
    if config.ALLOWED_GROUP_IDS:
        text += (
            "\n\n👥 <b>已授权群聊</b>\n@机器人 并附上域名，符合条件时会直接公开提交。"
        )
    if config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED:
        rows.append([CLIENT])
    return Page(text, InlineKeyboardMarkup([*rows, [GUIDE, HOME]]))


def prompt(add: bool, count: int | None, remaining: int) -> Page:
    if add:
        text = (
            "➕ <b>添加直连规则</b>\n\n请发给我一个域名，例如 <code>shop.example.com</code>。\n\n"
            "我会检查主域名 <code>example.com</code>。这条规则也会覆盖它的所有子域名。\n\n"
            "📋 检查通过后先看预览。只有点「确认公开提交」才会写入 GitHub。\n\n"
            f"📊 当前还可添加 {remaining} 条，按过去 60 分钟计算。"
        )
    else:
        text = (
            "🔍 <b>查询直连状态</b>\n\n请发给我一个域名，比如 <code>shop.example.com</code>。\n\n"
            "我会告诉你有没有规则覆盖它，以及是否值得添加。查询不会修改规则。"
        )
        if count is not None:
            text += f"\n\n📊 规则库现有 {count:,} 条直连规则。"
    return Page(text, InlineKeyboardMarkup([[GUIDE], [QUERY if add else ADD, HOME]]))


def query_screen(
    domain: str, rules: dict, geosite: bool | None, info: dict, *, has_quota: bool
) -> Screen:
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
        advice = "不用重复添加。如果设备仍在走代理，请检查是否已更新规则，以及是否有其他规则优先匹配。"
    elif unavailable or geosite is None:
        title = "⚠️ 暂时无法完整核对规则"
        advice = "现在还不能确定是否需要添加。稍后再发一次这个域名就好。"
    elif failed:
        title, advice = {
            "nxdomain": (
                "🔎 没有找到这个域名",
                "请检查拼写，或从浏览器地址栏复制域名再试。",
            ),
            "empty_dns": (
                "ℹ️ 没有可用的地址记录",
                "暂时无法判断这个域名是否适合直连，建议先不添加。",
            ),
        }.get(
            info.get("error_code"),
            ("⚠️ 暂时无法判断网络归属", "请稍后再发一次这个域名。"),
        )
    elif not target:
        title = "⚠️ 无法提取可注册域名"
        advice = "请发送完整的网站域名，例如 <code>shop.example.com</code>。"
    elif signals and not has_quota:
        title = "🔍 暂无直连规则覆盖"
        advice = "过去一小时的添加次数已用完。你可以继续查询，稍后再试着添加。"
    elif signals:
        title = "💡 可以继续检查"
        advice = f"还没有规则覆盖这个域名。点「检查并预览」核对主域名 <code>{escape(target)}</code>，这一步不会提交。"
        can_add = True
    else:
        title = "ℹ️ 暂不建议添加直连规则"
        advice = "目前没有足够的证据表明这个网站适合直连。建议先保持现状。"

    def status(value):
        if value is None:
            return "暂不可用"
        return "已覆盖" if value else "未收录"

    lines = [
        f"<b>{title}</b>",
        f"<code>{escape(domain)}</code>",
        "",
        advice,
        "",
        "📂 补充规则库　" + status(None if unavailable else existing),
        "📚 国内域名列表　" + status(geosite),
    ]
    details = [
        "🔎 <b>查询详情</b>",
        f"<code>{escape(domain)}</code>",
        "",
        f"GitHub 规则　{status(None if unavailable else existing)}",
        f"GeoSite CN　{status(geosite)}",
    ]
    if failed:
        details.append("网络归属　暂无结论")
    elif signals:
        details.append("中国大陆归属　" + "、".join(signals))
    else:
        details.append("网络归属　未达到直连条件")
    if target and target != domain:
        details.append(f"主域名　<code>{escape(target)}</code>")
    if matches:
        details.extend(["", "📋 <b>命中规则</b>"])
        for match in matches[:3]:
            details.append(
                f"第 {match['line']} 行　<code>{escape(match['rule'][:280])}</code>"
            )
    if info.get("details"):
        details.extend(["", "🌐 <b>解析与归属</b>"])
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
        rows.append([button("➕ 检查并预览", f"review|{screen.token}")])
    toggle = (
        button("↩️ 返回摘要", f"summary|{screen.token}")
        if detail
        else button("🔎 查看详情", f"details|{screen.token}")
    )
    rows.extend([[toggle], [button("🔍 查询其他域名", "query_domain"), HOME]])
    return Page(
        screen.details if detail else screen.summary, InlineKeyboardMarkup(rows)
    )


def preview(screen: Screen, repo: str, announce: bool = False) -> Page:
    force = screen.step == Step.FORCE
    lines = [
        "🛡️ <b>确认管理员添加</b>" if force else "📋 <b>提交前预览</b>",
        "",
        f"<code>DOMAIN-SUFFIX,{escape(screen.domain)}</code>",
        f"确认后，<code>{escape(screen.domain)}</code> 和它的所有子域名都会被这条规则覆盖。",
        "",
        "仅跳过归属地限制。域名仍需能解析，且不能已被规则覆盖。"
        if force
        else escape(screen.reason),
        "",
        f"📂 公开仓库　{escape(repo)}",
        f"👤 提交者　{escape(screen.author)}",
    ]
    if screen.description:
        lines.append(f"📝 公开说明　{escape(screen.description)}")
    elif not force:
        lines.append("📝 说明可留空，填写后会回到这里确认。")
    lines.extend(["", "规则、署名、时间和填写的说明会保留在 GitHub 提交历史中。"])
    if announce:
        lines.append("📣 提交成功后还会在群组播报。")
    rows = [[button("✅ 确认公开提交", f"publish|{screen.token}")]]
    if not force:
        note = [
            button(
                "✏️ 修改说明" if screen.description else "📝 填写说明（可选）",
                f"note|{screen.token}",
            )
        ]
        if screen.description:
            note.append(button("🗑️ 移除说明", f"clear|{screen.token}"))
        rows.append(note)
    rows.append([button("↩️ 取消", f"cancel|{screen.token}")])
    return Page("\n".join(lines), InlineKeyboardMarkup(rows))


def note_page(screen: Screen, invalid: bool = False) -> Page:
    text = ("✏️ <b>请重新填写说明</b>" if invalid else "📝 <b>填写公开说明</b>") + (
        f"\n<code>{escape(screen.domain)}</code>\n\n"
        "发送一行文字，最多 20 个字符。请勿填写个人或敏感信息。\n"
        "发送后将返回预览，等待你确认。"
    )
    return Page(
        text,
        InlineKeyboardMarkup(
            [
                [
                    button("📋 返回预览", f"back|{screen.token}"),
                    button("↩️ 取消", f"cancel|{screen.token}"),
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
            f"🎉 <b>直连规则已添加</b>\n<code>DOMAIN-SUFFIX,{escape(domain)}</code>"
            "\n\n规则已写入 GitHub。请在设备上更新规则，或等待下一次自动更新。"
            f"\n\n📊 当前还可添加 {result['rate_limit_remaining']} 条。"
        )
        if result.get("commit_url"):
            rows.append(
                [InlineKeyboardButton("🔗 查看 GitHub 提交", url=result["commit_url"])]
            )
    else:
        title = {"exists": "✅ 已覆盖，无需添加", "rejected": "ℹ️ 未通过直连检查"}.get(
            action, "⏳ 暂时无法确认提交结果" if uncertain else "⚠️ 未能添加直连规则"
        )
        text = f"<b>{title}</b>\n<code>{escape(domain)}</code>\n\n{escape(result['message'])}"
        if admin_action:
            rows.append([button("🛡️ 管理员添加…", admin_action)])
    if not group:
        rows.append(
            [QUERY if uncertain else button("➕ 添加其他域名", "add_direct_rule"), HOME]
        )
    return Page(text, InlineKeyboardMarkup(rows) if rows else None)
