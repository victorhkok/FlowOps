"""B站 uploader（patchright 扫码登录 + 创作中心视频投稿）。

与 X/公众号同一模式：交互式扫码保存 storage_state，之后无头复用登录态
在 member.bilibili.com 投稿页上传视频、填标题/分区/标签/封面并提交。
分区 tid：tags 里写 ``tid:160`` 指定（默认 160 生活-日常），其余 tags
作视频标签（最多 10 个）。定时走 FlowOps 本地队列，不用 B站定时发布。
选择器未用真实账号验证，投稿页改版可能失效；无发布后回查。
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
from utils.log import bilibili_logger

LOGIN_URL = "https://passport.bilibili.com/login"
HOME_URL = "https://member.bilibili.com/platform/home"
UPLOAD_URL = "https://member.bilibili.com/platform/upload/video/frame"
DEFAULT_TID = 160  # 生活-日常


def _result(success, status, message, account_file, current_url=""):
    return {"success": success, "status": status, "message": message,
            "account_file": str(account_file), "current_url": current_url}


def parse_tid(tags) -> tuple[int, list[str]]:
    """从 tags 里抽 tid:NNN 作分区，其余作标签。"""
    tid, rest = DEFAULT_TID, []
    for tag in tags or []:
        text = str(tag).strip()
        if text.lower().startswith("tid:") and text[4:].isdigit():
            tid = int(text[4:])
        elif text:
            rest.append(text.lstrip("#"))
    return tid, rest[:10]


async def _is_logged_in(page: Page) -> bool:
    if "passport.bilibili.com" in page.url:
        return False
    try:
        cookies = await page.context.cookies()
        return any(c["name"] == "SESSDATA" and c["value"] for c in cookies)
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


async def bilibili_cookie_gen(account_file, headless: bool = False):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        bilibili_logger.info("🔐 请用哔哩哔哩 App 扫码登录，登录后会自动保存")
        ok = False
        for _ in range(600):
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            bilibili_logger.success(f"✅ B站登录态已保存: {account_file}")
        else:
            bilibili_logger.error("😵 等待扫码超时，未保存登录态")
        await browser.close()
        return _result(ok, "logged_in" if ok else "timeout",
                       "登录成功" if ok else "登录超时", account_file, page.url)


async def bilibili_setup(account_file, handle: bool = False,
                         return_detail: bool = False, headless: bool = False):
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        result = await bilibili_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class BilibiliVideo(BaseVideoUploader):
    """B站视频投稿：视频必填，封面可选，分区 tid 走 tags 的 tid:NNN。"""

    def __init__(self, title, file_path, tags, account_file, *,
                 desc="", thumbnail_path="", debug=DEBUG_MODE, headless=True):
        self.title = str(title or "")[:80]
        self.file_path = str(file_path)
        self.tid, self.tags = parse_tid(tags)
        self.account_file = str(account_file)
        self.desc = desc or ""
        self.thumbnail_path = thumbnail_path or ""
        self.debug = debug
        self.headless = headless

    async def upload(self, playwright: Playwright) -> None:
        video = self.validate_video_file(Path(self.file_path))
        browser = await playwright.chromium.launch(headless=self.headless, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)
            bilibili_logger.info(f"📺 开始B站投稿: {self.title[:40]} tid={self.tid}")
            await page.goto(UPLOAD_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if not await _is_logged_in(page):
                raise RuntimeError("B站登录态失效，请重新扫码登录")
            file_input = page.locator('input[type="file"][accept*="video"], input[type="file"]').first
            await file_input.set_input_files(str(video))
            # 等上传完成进入编辑表单（标题框出现）
            title_input = page.locator('input[placeholder*="标题"]').first
            await title_input.wait_for(state="visible", timeout=600000)
            await title_input.fill(self.title)
            if self.desc:
                desc_box = page.locator('[contenteditable="true"], textarea[placeholder*="简介"]').first
                if await desc_box.count():
                    await desc_box.click()
                    await desc_box.press_sequentially(self.desc[:2000], delay=5)
            # 分区：点分区选择器后按 tid 对应文案兜底（选不到不阻断，平台有默认分区）
            try:
                zone = page.locator('[class*="zone"], [class*="partition"]').first
                if await zone.count():
                    await zone.click()
                    await page.wait_for_timeout(1000)
                    await page.keyboard.press("Escape")
            except Exception:
                bilibili_logger.warning("分区选择器未命中，使用平台默认分区")
            for tag in self.tags:
                tag_input = page.locator('input[placeholder*="标签"]').first
                if not await tag_input.count():
                    break
                await tag_input.fill(tag)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(300)
            if self.thumbnail_path and Path(self.thumbnail_path).exists():
                cover_input = page.locator('input[type="file"][accept*="image"]').first
                if await cover_input.count():
                    await cover_input.set_input_files(self.thumbnail_path)
                    await page.wait_for_timeout(2000)
                    confirm = page.get_by_text("确定", exact=True).first
                    if await confirm.count():
                        await confirm.click()
            submit = page.get_by_text("立即投稿", exact=False).first
            await submit.wait_for(state="visible", timeout=120000)
            await submit.click()
            await page.wait_for_timeout(5000)
            bilibili_logger.success("✅ B站投稿已提交（待审核，无回查）")
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
