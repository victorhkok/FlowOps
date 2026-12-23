"""雪球 uploader（patchright 扫码/交互登录 + 图文/视频发布）。

与 X/公众号同一模式：交互式登录保存 storage_state，之后无头复用后台。
雪球 article=长文，其余=动态（可纯文字）。定时走 FlowOps 本地队列。
选择器未用真实账号验证，后台改版可能失效；无发布后回查。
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
from utils.log import xueqiu_logger

LOGIN_URL = "https://xueqiu.com/"
HOME_URL = "https://xueqiu.com/"
GRAPHIC_URL = "https://xueqiu.com/write/v2"
VIDEO_URL = "https://xueqiu.com/"


def _result(success, status, message, account_file, current_url=""):
    return {"success": success, "status": status, "message": message,
            "account_file": str(account_file), "current_url": current_url}


async def _is_logged_in(page: Page) -> bool:
    if "/login" in page.url:
        return False
    try:
        cookies = await page.context.cookies()
        return any(c["name"] in ('xq_a_token', 'xq_r_token', 'u') and c["value"]
                   for c in cookies)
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


async def xueqiu_cookie_gen(account_file, headless: bool = False):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        xueqiu_logger.info("🔐 请用雪球 扫码登录雪球，登录后会自动保存")
        ok = False
        for _ in range(600):
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            xueqiu_logger.success(f"✅ 雪球登录态已保存: {account_file}")
        else:
            xueqiu_logger.error("😵 等待扫码超时，未保存登录态")
        await browser.close()
        return _result(ok, "logged_in" if ok else "timeout",
                       "登录成功" if ok else "登录超时", account_file, page.url)


async def xueqiu_setup(account_file, handle: bool = False,
                        return_detail: bool = False, headless: bool = False):
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        result = await xueqiu_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class XueqiuPost(BaseVideoUploader):
    """雪球图文/长文或视频。"""

    def __init__(self, title, file_paths, tags, account_file, *,
                 desc="", content_type="image-text", thumbnail_path="",
                 debug=DEBUG_MODE, headless=True):
        self.title = str(title or "")[:50]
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

    async def _publish_graphic(self, page: Page) -> None:
        await page.goto(GRAPHIC_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        title_input = page.locator('textarea[placeholder*="标题"], input[placeholder*="标题"]').first
        if await title_input.count():
            try:
                await title_input.wait_for(state="visible", timeout=10000)
                await title_input.fill(self.title)
            except Exception:
                pass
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
        await page.wait_for_timeout(4000)

    async def _publish_video(self, page: Page) -> None:
        videos = [p for p in self.file_paths
                  if Path(p).suffix.lower() not in self.SUPPORTED_IMAGE_EXTENSIONS]
        if not videos:
            raise ValueError("雪球视频发布缺少视频文件")
        video = self.validate_video_file(Path(videos[0]))
        await page.goto(VIDEO_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        file_input = page.locator('input[type="file"][accept*="video"], input[type="file"]').first
        await file_input.set_input_files(str(video))
        title_input = page.locator('textarea[placeholder*="标题"], input[placeholder*="标题"]').first
        await title_input.wait_for(state="visible", timeout=600000)
        await title_input.fill(self.title)
        if self.desc:
            desc_box = page.locator('[contenteditable="true"], textarea[placeholder*="简介"]').first
            if await desc_box.count():
                await desc_box.click()
                await desc_box.press_sequentially(self.desc[:2000], delay=5)
        publish = page.get_by_text("发布", exact=True).first
        await publish.wait_for(state="visible", timeout=120000)
        await publish.click()
        await page.wait_for_timeout(5000)

    async def upload(self, playwright: Playwright) -> None:
        if not self.title:
            raise ValueError("雪球标题不能为空")
        browser = await playwright.chromium.launch(headless=self.headless, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)
            xueqiu_logger.info(f"📰 开始雪球发布({self.content_type}): {self.title[:40]}")
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(2000)
            if not await _is_logged_in(page):
                raise RuntimeError("雪球登录态失效，请重新扫码登录")
            if self.content_type == "video":
                await self._publish_video(page)
            else:
                await self._publish_graphic(page)
            xueqiu_logger.success("✅ 雪球内容已提交（待审核，无回查）")
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
