"""Facebook Page uploader（patchright 交互登录 + 发布）。

与 X 同一模式：交互式登录保存 storage_state，之后无头复用登录态发布。
登录可能触发验证码/异常登录校验（checkpoint/challenge），必须本人完成；
自动化发布过频有封号风险，低频、人工确认。定时走 FlowOps 本地队列。
选择器未用真实账号验证，平台改版可能失效；无发布后回查。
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
from utils.log import facebook_logger

LOGIN_URL = "https://www.facebook.com/login"
HOME_URL = "https://www.facebook.com/"
AUTH_COOKIES = ('c_user','xs')
LOGIN_HINTS = ('/login','/checkpoint')
MAX_TEXT_LENGTH = 5000


def _result(success, status, message, account_file, current_url=""):
    return {"success": success, "status": status, "message": message,
            "account_file": str(account_file), "current_url": current_url}


def compose_text(title: str, desc: str = "", tags=None) -> str:
    parts = [str(title or "").strip()]
    if str(desc or "").strip():
        parts.append(str(desc).strip())
    tag_text = " ".join(
        f"#{str(tag).strip().lstrip('#')}" for tag in (tags or []) if str(tag).strip())
    if tag_text:
        parts.append(tag_text)
    text = "\n".join(part for part in parts if part)
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    suffix = f"\n{tag_text}" if tag_text else ""
    budget = MAX_TEXT_LENGTH - len(suffix)
    return text[:max(budget, 0)].rstrip() + suffix


async def _is_logged_in(page: Page) -> bool:
    if any(hint in page.url for hint in LOGIN_HINTS):
        return False
    try:
        cookies = await page.context.cookies()
        return any(c["name"] in AUTH_COOKIES and c["value"] for c in cookies)
    except Exception:
        return False


async def cookie_auth(account_file) -> bool:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(account_file) or account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            return await _is_logged_in(page)
        except Exception:
            return False
        finally:
            await browser.close()


async def facebook_cookie_gen(account_file, headless: bool = False):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        facebook_logger.info("🔐 请在弹出的浏览器里登录 Facebook Page（可能要验证码），登录后会自动保存")
        ok = False
        for _ in range(600):
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            facebook_logger.success(f"✅ Facebook Page 登录态已保存: {account_file}")
        else:
            facebook_logger.error("😵 等待登录超时，未保存登录态")
        await browser.close()
        return _result(ok, "logged_in" if ok else "timeout",
                       "登录成功" if ok else "登录超时", account_file, page.url)


async def facebook_setup(account_file, handle: bool = False,
                      return_detail: bool = False, headless: bool = False):
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        result = await facebook_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class FacebookPost(BaseVideoUploader):
    """Facebook Page 帖子：文字（标题+正文+话题）+ 可选媒体。"""

    def __init__(self, title, file_paths, tags, account_file, *,
                 desc="", content_type="image-text", thumbnail_path="",
                 debug=DEBUG_MODE, headless=True):
        self.title = str(title or "")
        if isinstance(file_paths, (str, Path)):
            file_paths = [file_paths] if str(file_paths) else []
        self.file_paths = [str(p) for p in (file_paths or []) if str(p).strip()]
        self.tags = tags or []
        self.account_file = str(account_file)
        self.desc = desc or ""
        self.content_type = content_type or "image-text"
        self.thumbnail_path = thumbnail_path or ""
        self.debug = debug
        self.headless = headless

    async def upload(self, playwright: Playwright) -> None:
        text = compose_text(self.title, self.desc, self.tags)
        media = []
        for raw in self.file_paths:
            path = Path(raw)
            if path.suffix.lower() in self.SUPPORTED_IMAGE_EXTENSIONS:
                media.append(str(self.validate_image_file(path)))
            else:
                media.append(str(self.validate_video_file(path)))
        if not text and not media:
            raise ValueError("内容不能为空")

        browser = await playwright.chromium.launch(headless=self.headless, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)
            facebook_logger.info(f"📰 开始 Facebook Page 发布({self.content_type}): {text[:40]}")
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if not await _is_logged_in(page):
                raise RuntimeError("Facebook Page 登录态失效，请重新登录")

            # 主页 composer：点 What's on your mind 展开对话框，填文字，媒体走 file input，点 Post
            # 注意：以个人身份登录时发到个人主页；发 Page 需先在浏览器里切换到 Page 身份
            editor = page.locator('div[role="textbox"]').first
            await editor.wait_for(state="visible", timeout=30000)
            await editor.click()
            await page.wait_for_timeout(2000)
            editor = page.locator('div[role="dialog"] div[role="textbox"], div[role="textbox"]').last
            await editor.click()
            await editor.press_sequentially(text, delay=5)
            if media:
                file_input = page.locator('input[type="file"]').first
                if await file_input.count():
                    await file_input.set_input_files(media)
                    await page.wait_for_timeout(8000)
            post = page.locator('div[aria-label="Post"][role="button"], div[aria-label="发布"][role="button"]').first
            await post.wait_for(state="visible", timeout=30000)
            await post.click()
            await page.wait_for_timeout(6000)

            facebook_logger.success("✅ Facebook Page 内容已提交（无回查）")
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
