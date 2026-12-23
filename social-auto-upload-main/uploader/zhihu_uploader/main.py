"""知乎 uploader（patchright 扫码登录 + 文章/想法发布）。

与 X/公众号同一模式：交互式扫码保存 storage_state，之后无头复用。
- 文章：zhuanlan.zhihu.com/write 填标题+正文（desc 走纯文本段落，
  图片逐张上传插入），点发布。
- 想法：无标题长文时走 zhihu.com/pin 发想法（标题+正文拼一条）。
content_type=article 走文章，其余有 desc 且无图走想法。
选择器未用真实账号验证，知乎改版可能失效；无发布后回查。
知乎对自动化敏感，建议低频人工确认。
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
from utils.log import zhihu_logger

LOGIN_URL = "https://www.zhihu.com/signin"
HOME_URL = "https://www.zhihu.com/"
WRITE_URL = "https://zhuanlan.zhihu.com/write"
PIN_URL = "https://www.zhihu.com/pin"


def _result(success, status, message, account_file, current_url=""):
    return {"success": success, "status": status, "message": message,
            "account_file": str(account_file), "current_url": current_url}


async def _is_logged_in(page: Page) -> bool:
    if "/signin" in page.url:
        return False
    try:
        cookies = await page.context.cookies()
        return any(c["name"] == "z_c0" and c["value"] for c in cookies)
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


async def zhihu_cookie_gen(account_file, headless: bool = False):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        zhihu_logger.info("🔐 请用知乎 App 扫码登录，登录后会自动保存")
        ok = False
        for _ in range(600):
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            zhihu_logger.success(f"✅ 知乎登录态已保存: {account_file}")
        else:
            zhihu_logger.error("😵 等待扫码超时，未保存登录态")
        await browser.close()
        return _result(ok, "logged_in" if ok else "timeout",
                       "登录成功" if ok else "登录超时", account_file, page.url)


async def zhihu_setup(account_file, handle: bool = False,
                      return_detail: bool = False, headless: bool = False):
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        result = await zhihu_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class ZhihuPost(BaseVideoUploader):
    """知乎文章（content_type=article）或想法（其余）。"""

    def __init__(self, title, file_paths, tags, account_file, *,
                 desc="", content_type="article", debug=DEBUG_MODE, headless=True):
        self.title = str(title or "")[:100]
        if isinstance(file_paths, (str, Path)):
            file_paths = [file_paths] if str(file_paths) else []
        self.file_paths = [str(p) for p in (file_paths or []) if str(p).strip()]
        self.tags = tags or []
        self.account_file = str(account_file)
        self.desc = desc or ""
        self.content_type = content_type or "article"
        self.debug = debug
        self.headless = headless

    async def _publish_article(self, page: Page) -> None:
        await page.goto(WRITE_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        title_input = page.locator('textarea[placeholder*="标题"], input[placeholder*="标题"]').first
        await title_input.wait_for(state="visible", timeout=30000)
        await title_input.fill(self.title)
        editor = page.locator('[contenteditable="true"]').first
        await editor.click()
        await editor.press_sequentially(self.desc or self.title, delay=5)
        for raw in self.file_paths:
            path = Path(raw)
            if path.suffix.lower() not in self.SUPPORTED_IMAGE_EXTENSIONS:
                continue
            file_input = page.locator('input[type="file"][accept*="image"]').first
            if await file_input.count():
                await file_input.set_input_files(str(self.validate_image_file(path)))
                await page.wait_for_timeout(3000)
        publish = page.get_by_text("发布", exact=True).first
        await publish.wait_for(state="visible", timeout=30000)
        await publish.click()
        await page.wait_for_timeout(3000)
        confirm = page.get_by_text("确认发布", exact=False).first
        if await confirm.count():
            await confirm.click()
            await page.wait_for_timeout(3000)

    async def _publish_pin(self, page: Page) -> None:
        text = "\n".join(p for p in [self.title, self.desc] if p.strip())
        if self.tags:
            text += "\n" + " ".join(f"#{str(t).lstrip('#')}" for t in self.tags)
        await page.goto(PIN_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        editor = page.locator('[contenteditable="true"], textarea').first
        await editor.wait_for(state="visible", timeout=30000)
        await editor.click()
        await editor.press_sequentially(text[:2000], delay=5)
        publish = page.get_by_text("发布", exact=True).first
        await publish.wait_for(state="visible", timeout=30000)
        await publish.click()
        await page.wait_for_timeout(3000)

    async def upload(self, playwright: Playwright) -> None:
        if not self.title and not self.desc:
            raise ValueError("知乎内容不能为空")
        browser = await playwright.chromium.launch(headless=self.headless, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)
            zhihu_logger.info(f"📝 开始知乎发布({self.content_type}): {self.title[:40]}")
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)
            if not await _is_logged_in(page):
                raise RuntimeError("知乎登录态失效，请重新扫码登录")
            if self.content_type == "article":
                await self._publish_article(page)
            else:
                await self._publish_pin(page)
            zhihu_logger.success("✅ 知乎内容已提交（无回查）")
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
