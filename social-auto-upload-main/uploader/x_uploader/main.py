"""X (Twitter) uploader (browser automation via x.com).

与 YouTube/TikTok 同一模式：交互式登录保存 storage_state，之后无头复用
登录态发推。X 没有扫码登录，登录页要输账号/密码，可能触发邮箱或手机
验证码与异常登录校验，必须由账号本人完成；自动化发推频率过高有冻结
风险，调用方应低频、人工确认。

发推走主页 composer（data-testid 选择器，X 官方前端长期稳定）：
- 纯文字：填 tweetTextarea_0，点 tweetButtonInline
- 带图/带视频：先给隐藏 file input 塞文件，等媒体预览出现再发
定时不走 X 自带排期，由 FlowOps 本地队列到点触发（与其它平台一致）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from patchright.async_api import Page, Playwright, async_playwright

from conf import DEBUG_MODE
from uploader.base_video import BaseVideoUploader
from utils.account_browser import save_account_storage_state
from utils.base_social_media import set_init_script
from utils.credential_crypto import materialize_storage_state
from utils.log import x_logger

try:
    # 国内直连 x.com 不通；ir4c 等海外机器不需要。在 conf.py 设
    # X_PROXY = "http://127.0.0.1:7890" 可走本地代理，不设则直连。
    from conf import X_PROXY
except Exception:
    X_PROXY = None

HOME_URL = "https://x.com/home"
LOGIN_URL = "https://x.com/i/flow/login"
COMPOSE_URL = "https://x.com/compose/post"
MAX_TEXT_LENGTH = 280  # 免费账号单条上限；Premium 长文未接入


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


def _build_login_result(success, status, message, account_file, current_url=""):
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "current_url": current_url,
    }


def compose_text(title: str, desc: str = "", tags=None) -> str:
    """标题 + 正文 + 话题拼成一条推文，超 280 字截断并保留话题。"""
    parts = [str(title or "").strip()]
    if str(desc or "").strip():
        parts.append(str(desc).strip())
    tag_text = " ".join(
        f"#{str(tag).strip().lstrip('#')}" for tag in (tags or []) if str(tag).strip()
    )
    if tag_text:
        parts.append(tag_text)
    text = "\n".join(part for part in parts if part)
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    # 先保话题：正文部分截断
    suffix = f"\n{tag_text}" if tag_text else ""
    budget = MAX_TEXT_LENGTH - len(suffix)
    return text[: max(budget, 0)].rstrip() + suffix


async def _is_logged_in(page: Page) -> bool:
    url = page.url
    if "/i/flow/login" in url or "/login" in url:
        return False
    try:
        return await page.locator('[data-testid="SideNav_AccountSwitcher_Button"]').count() > 0
    except Exception:
        return False


async def cookie_auth(account_file) -> bool:
    """登录态是否仍有效：带 cookie 打开主页，没被踢回登录页且有账号切换钮。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True, channel="chrome",
            proxy={"server": X_PROXY} if X_PROXY else None,
        )
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(account_file) or account_file
            )
            context = await set_init_script(context)
            page = await context.new_page()
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            return await _is_logged_in(page)
        except Exception:
            return False
        finally:
            await browser.close()


async def x_cookie_gen(account_file, headless: bool = False):
    """交互式登录：开浏览器让本人登录 X（可能要验证码），进主页后保存登录态。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=False, channel="chrome",
            proxy={"server": X_PROXY} if X_PROXY else None,
        )
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        x_logger.info(_msg("🔐", "请在弹出的浏览器里登录 X 账号（可能要邮箱/手机验证码），登录后会自动保存"))
        ok = False
        for _ in range(600):  # 最多等 10 分钟
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)  # 让 cookie 落定
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            x_logger.success(_msg("✅", f"X 登录态已保存: {account_file}"))
        else:
            x_logger.error(_msg("😵", "等待登录超时，未保存登录态"))
        await browser.close()
        return _build_login_result(
            ok, "logged_in" if ok else "timeout",
            "登录成功" if ok else "登录超时", account_file, page.url,
        )


async def x_setup(account_file, handle: bool = False, return_detail: bool = False, headless: bool = False):
    """校验登录态，失效且 handle=True 时拉起交互式登录。"""
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        x_logger.info(_msg("🥹", "X 登录态不存在或失效，准备打开浏览器登录"))
        result = await x_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _build_login_result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class XPost(BaseVideoUploader):
    """一条推文：文字必填（标题+正文+话题），媒体文件可选（图或视频）。"""

    def __init__(self, title, file_paths, tags, account_file, *,
                 desc="", debug=DEBUG_MODE, headless=True):
        self.title = title
        if isinstance(file_paths, (str, Path)):
            file_paths = [file_paths] if str(file_paths) else []
        self.file_paths = [str(p) for p in (file_paths or []) if str(p).strip()]
        self.tags = tags or []
        self.account_file = str(account_file)
        self.desc = desc or ""
        self.debug = debug
        self.headless = headless

    async def upload(self, playwright: Playwright) -> None:
        text = compose_text(self.title, self.desc, self.tags)
        if not text:
            raise ValueError("推文内容不能为空")
        media = []
        for raw in self.file_paths:
            path = Path(raw)
            if path.suffix.lower() in self.SUPPORTED_IMAGE_EXTENSIONS:
                media.append(str(self.validate_image_file(path)))
            else:
                media.append(str(self.validate_video_file(path)))

        browser = await playwright.chromium.launch(
            headless=self.headless, channel="chrome",
            proxy={"server": X_PROXY} if X_PROXY else None,
        )
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file
            )
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)

            x_logger.info(_msg("🐦", f"开始发推: {text[:40]}"))
            await page.goto(COMPOSE_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if not await _is_logged_in(page):
                raise RuntimeError("X 登录态失效，请重新执行 login")

            editor = page.locator('[data-testid="tweetTextarea_0"]').first
            await editor.wait_for(state="visible", timeout=30000)
            await editor.click()
            await editor.press_sequentially(text, delay=10)

            if media:
                file_input = page.locator('input[type="file"][data-testid="fileInput"]').first
                await file_input.set_input_files(media)
                # 等媒体预览/上传进度结束：附件区出现且进度条消失
                await page.locator('[data-testid="attachments"]').first.wait_for(
                    state="visible", timeout=120000)
                for _ in range(120):
                    if await page.locator('[role="progressbar"]').count() == 0:
                        break
                    await page.wait_for_timeout(1000)

            post_button = page.locator(
                '[data-testid="tweetButton"], [data-testid="tweetButtonInline"]'
            ).first
            await post_button.wait_for(state="visible", timeout=30000)
            if await post_button.is_disabled():
                raise RuntimeError("X 发推按钮不可用（内容超限或媒体未传完）")
            await post_button.click()
            await page.wait_for_timeout(4000)
            # composer 关闭/跳回主页视为已提交；无远端回查，状态机记未验证
            x_logger.success(_msg("✅", "推文已提交"))
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
