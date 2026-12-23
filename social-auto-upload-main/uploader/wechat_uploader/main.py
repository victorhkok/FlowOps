"""微信公众号 uploader（草稿模式，browser automation via mp.weixin.qq.com）。

公众号发表/群发最后一步必须管理员扫码确认，无法也不应全自动。这里只做
草稿模式：扫码登录保存 storage_state，之后无头复用登录态，把标题、正文、
封面、摘要填入「新建图文」并保存为草稿，绝不点击群发/发表/保存并群发。
管理员在公众号后台草稿箱里检查后自行群发。

注意：
- 公众号后台登录态较短（通常数小时到数天），过期后需管理员重新扫码；
  保活探针基线因此设得比其它平台短。
- 编辑器是 UEditor 富文本，页面改版可能导致选择器失效；所有关键按钮都
  按可见文案定位并做黑名单校验，宁可失败也不误点群发。
- 正文图片走编辑器图片上传（本地文件），单图大小/格式受公众号限制
  （常见上限约 10MB，jpg/png/gif），超限图片会上传失败并跳过记录。
定时不走公众号自带排期，由 FlowOps 本地队列到点触发存草稿。
"""
from __future__ import annotations

import asyncio
import html as html_lib
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from patchright.async_api import Page, Playwright, async_playwright

from conf import DEBUG_MODE
from uploader.base_video import BaseVideoUploader
from utils.account_browser import save_account_storage_state
from utils.base_social_media import set_init_script
from utils.credential_crypto import materialize_storage_state
from utils.log import wechat_logger

HOME_URL = "https://mp.weixin.qq.com/"
# 草稿箱列表（需带 token，运行时从登录后 URL 提取拼接）
DRAFT_BOX_PATH = "/cgi-bin/appmsg?begin=0&count=10&type=10&action=list_card&token={token}&lang=zh_CN"
# 新建图文编辑页（type=10 图文消息）
EDITOR_PATH = "/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=10&token={token}&lang=zh_CN"
TITLE_MAX = 64      # 公众号标题上限 64 字
DIGEST_MAX = 120    # 摘要上限 120 字
# 绝不点击的按钮文案（群发相关）；保存草稿前逐一校验目标按钮不在此列
FORBIDDEN_BUTTON_TEXTS = ("群发", "发表", "保存并群发", "定时群发", "发布")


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


def extract_token(url: str) -> str:
    """从登录后后台 URL 提取 token 参数（拼草稿箱/编辑页地址用）。"""
    try:
        values = parse_qs(urlparse(str(url or "")).query).get("token") or []
        return str(values[0]) if values else ""
    except Exception:
        return ""


def make_digest(desc: str, limit: int = DIGEST_MAX) -> str:
    """摘要：取正文纯文本前 limit 字（去掉 Markdown 标记与空白）。"""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", str(desc or ""))
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[#>*`_~\-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _inline_md(text: str) -> str:
    """行内 Markdown：粗体/斜体/行内代码/链接，先转义再替换。"""
    out = html_lib.escape(text)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2">\1</a>', out,
    )
    return out


def markdown_to_wechat_html(desc: str) -> str:
    """Markdown/纯文本 → 公众号编辑器可粘贴的 HTML。

    只做保守子集：标题、段落、粗斜体、链接、引用、无序/有序列表、代码块、
    分隔线。图片语法 ![alt](url) 只保留 http(s) 外链图（公众号会转存），
    本地图片由上传流程单独插入，不在这里处理。
    """
    lines = str(desc or "").replace("\r\n", "\n").split("\n")
    blocks: list[str] = []
    para: list[str] = []
    list_items: list[str] = []
    list_tag = ""
    in_code = False
    code_lines: list[str] = []

    def flush_para():
        if para:
            blocks.append("<p>" + "<br>".join(_inline_md(x) for x in para) + "</p>")
            para.clear()

    def flush_list():
        nonlocal list_tag
        if list_items:
            items = "".join(f"<li>{_inline_md(x)}</li>" for x in list_items)
            blocks.append(f"<{list_tag}>{items}</{list_tag}>")
            list_items.clear()
            list_tag = ""

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                blocks.append(
                    "<pre>" + html_lib.escape("\n".join(code_lines)) + "</pre>")
                code_lines.clear()
                in_code = False
            else:
                flush_para(); flush_list(); in_code = True
            continue
        if in_code:
            code_lines.append(line)
            continue
        if not stripped:
            flush_para(); flush_list()
            continue
        img = re.fullmatch(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", stripped)
        if img:
            flush_para(); flush_list()
            blocks.append(
                f'<p><img src="{html_lib.escape(img.group(2), quote=True)}" '
                f'alt="{html_lib.escape(img.group(1), quote=True)}"></p>')
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_para(); flush_list()
            level = min(len(heading.group(1)) + 1, 6)  # 正文从 h2 起
            blocks.append(f"<h{level}>{_inline_md(heading.group(2))}</h{level}>")
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            flush_para(); flush_list()
            blocks.append("<hr>")
            continue
        if stripped.startswith(">"):
            flush_para(); flush_list()
            blocks.append(
                f"<blockquote>{_inline_md(stripped.lstrip('> '))}</blockquote>")
            continue
        unordered = re.match(r"^[-*+]\s+(.*)$", stripped)
        ordered = re.match(r"^\d+[.、)]\s+(.*)$", stripped)
        if unordered or ordered:
            flush_para()
            tag = "ul" if unordered else "ol"
            if list_tag and list_tag != tag:
                flush_list()
            list_tag = tag
            list_items.append((unordered or ordered).group(1))
            continue
        flush_list()
        para.append(stripped)
    if in_code and code_lines:
        blocks.append("<pre>" + html_lib.escape("\n".join(code_lines)) + "</pre>")
    flush_para(); flush_list()
    return "\n".join(blocks) or "<p></p>"


async def _is_logged_in(page: Page) -> bool:
    """登录判定：URL 带 token 且页面出现后台特征（草稿箱/新的创作/公众号名称区）。"""
    if "mp.weixin.qq.com" not in page.url:
        return False
    if extract_token(page.url):
        return True
    try:
        for marker in ("草稿箱", "新的创作", "首页"):
            if await page.get_by_text(marker, exact=False).count() > 0:
                # 登录页也有「首页」类文案，必须同时没有扫码登录提示
                if await page.get_by_text("扫码登录", exact=False).count() == 0:
                    return True
    except Exception:
        pass
    return False


async def cookie_auth(account_file) -> bool:
    """登录态是否仍有效：带 cookie 打开后台，没被踢回扫码登录页。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel="chrome")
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


async def wechat_cookie_gen(account_file, headless: bool = False):
    """交互式登录：开浏览器显示公众号后台二维码，管理员微信扫码确认后保存登录态。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, channel="chrome")
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(HOME_URL, wait_until="domcontentloaded")
        wechat_logger.info(_msg("🔐", "请用管理员微信扫描弹出的公众号后台二维码并确认登录，登录后会自动保存"))
        ok = False
        for _ in range(600):  # 最多等 10 分钟
            if await _is_logged_in(page):
                await page.wait_for_timeout(2000)  # 让 cookie 落定
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await save_account_storage_state(context, account_file)
            wechat_logger.success(_msg("✅", f"微信公众号登录态已保存: {account_file}"))
        else:
            wechat_logger.error(_msg("😵", "等待扫码登录超时，未保存登录态"))
        await browser.close()
        return _build_login_result(
            ok, "logged_in" if ok else "timeout",
            "登录成功" if ok else "登录超时", account_file, page.url,
        )


async def wechat_setup(account_file, handle: bool = False, return_detail: bool = False, headless: bool = False):
    """校验登录态，失效且 handle=True 时拉起扫码登录。"""
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        wechat_logger.info(_msg("🥹", "微信公众号登录态不存在或失效，准备打开浏览器扫码登录"))
        result = await wechat_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _build_login_result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


class WeChatDraft(BaseVideoUploader):
    """一篇公众号图文草稿：标题+正文必填，封面/正文图片/摘要可选。

    files 为图片列表：第一张（或 thumbnail 指定图）作封面，其余插入正文。
    只保存草稿，绝不群发；群发由管理员在后台草稿箱确认。
    """

    def __init__(self, title, file_paths, tags, account_file, *,
                 desc="", thumbnail_path="", digest="",
                 debug=DEBUG_MODE, headless=True):
        self.title = str(title or "").strip()[:TITLE_MAX]
        if isinstance(file_paths, (str, Path)):
            file_paths = [file_paths] if str(file_paths) else []
        self.file_paths = [str(p) for p in (file_paths or []) if str(p).strip()]
        self.tags = tags or []  # 公众号无话题体系，保留参数对齐发布接口
        self.account_file = str(account_file)
        self.desc = desc or ""
        self.thumbnail_path = str(thumbnail_path or "")
        self.digest = (digest or make_digest(self.desc))[:DIGEST_MAX]
        self.debug = debug
        self.headless = headless

    def _split_images(self):
        """封面与正文图拆分：thumbnail 优先作封面，否则第一张图作封面。"""
        images = []
        for raw in self.file_paths:
            path = Path(raw)
            if path.suffix.lower() in self.SUPPORTED_IMAGE_EXTENSIONS:
                images.append(str(self.validate_image_file(path)))
            else:
                wechat_logger.warning(_msg("⚠️", f"公众号草稿只接受图片素材，跳过: {path.name}"))
        cover = ""
        if self.thumbnail_path and Path(self.thumbnail_path).exists():
            cover = str(self.validate_image_file(Path(self.thumbnail_path)))
            body_images = [p for p in images if p != cover]
        elif images:
            cover, body_images = images[0], images[1:]
        else:
            body_images = []
        return cover, body_images

    async def _fill_editor(self, page: Page, body_html: str, body_images) -> None:
        # 标题
        title_input = page.locator("#title, input[placeholder*='标题']").first
        await title_input.wait_for(state="visible", timeout=30000)
        await title_input.fill(self.title)
        # 正文：UEditor iframe 优先，其次页面内 contenteditable
        frame = None
        for candidate in page.frames:
            if "ueditor" in (candidate.url or "") or candidate.name.startswith("ueditor"):
                frame = candidate
                break
        if frame is not None:
            await frame.evaluate(
                "(html) => { document.body.innerHTML = html; }", body_html)
        else:
            editor = page.locator(
                "[contenteditable='true'].edui-editor-body, "
                "div[contenteditable='true']").first
            await editor.wait_for(state="visible", timeout=30000)
            await editor.evaluate(
                "(el, html) => { el.innerHTML = html; }", body_html)
        # 正文图片：走编辑器图片上传的隐藏 file input，逐张插入
        for image in body_images:
            try:
                file_input = page.locator(
                    "input[type='file'][accept*='image']").first
                await file_input.set_input_files(image)
                await page.wait_for_timeout(3000)
            except Exception as exc:
                wechat_logger.warning(
                    _msg("⚠️", f"正文图片上传失败已跳过 {Path(image).name}: {exc}"))

    async def _fill_cover_and_digest(self, page: Page, cover: str) -> None:
        if cover:
            try:
                # 封面区：先点「从正文选择/本地上传」类入口，再喂文件
                for text in ("本地上传", "从本地选择", "上传封面"):
                    entry = page.get_by_text(text, exact=False).first
                    if await entry.count() > 0:
                        await entry.click()
                        await page.wait_for_timeout(1000)
                        break
                cover_input = page.locator(
                    ".js_cover input[type='file'], "
                    "[class*='cover'] input[type='file']").first
                await cover_input.set_input_files(cover)
                await page.wait_for_timeout(3000)
                # 封面裁剪确认弹窗（如有）：只点「确定/完成」，不碰群发
                for text in ("确定", "完成"):
                    confirm = page.get_by_role("button", name=text).first
                    if await confirm.count() > 0 and await confirm.is_visible():
                        await confirm.click()
                        await page.wait_for_timeout(1000)
                        break
            except Exception as exc:
                wechat_logger.warning(_msg("⚠️", f"封面上传失败，草稿不带封面保存: {exc}"))
        if self.digest:
            try:
                digest_input = page.locator(
                    "#digest, textarea[placeholder*='摘要']").first
                if await digest_input.count() > 0:
                    await digest_input.fill(self.digest)
            except Exception as exc:
                wechat_logger.warning(_msg("⚠️", f"摘要填写失败已跳过: {exc}"))

    async def _save_draft(self, page: Page) -> None:
        """只点「保存为草稿」；按钮文案黑名单校验，找不到就失败，绝不群发。"""
        candidates = page.get_by_text("保存为草稿", exact=False)
        count = await candidates.count()
        for index in range(count):
            button = candidates.nth(index)
            try:
                text = (await button.inner_text()).strip()
            except Exception:
                continue
            if any(word in text for word in FORBIDDEN_BUTTON_TEXTS):
                continue
            if await button.is_visible():
                await button.click()
                await page.wait_for_timeout(4000)
                wechat_logger.success(_msg("✅", "草稿已保存，待管理员确认群发"))
                return
        raise RuntimeError("未找到「保存为草稿」按钮（编辑器可能改版），已中止，未群发")

    async def upload(self, playwright: Playwright) -> None:
        if not self.title:
            raise ValueError("公众号草稿标题不能为空")
        if not str(self.desc or "").strip():
            raise ValueError("公众号草稿正文不能为空")
        cover, body_images = self._split_images()
        body_html = markdown_to_wechat_html(self.desc)

        browser = await playwright.chromium.launch(
            headless=self.headless, channel="chrome")
        try:
            context = await browser.new_context(
                storage_state=materialize_storage_state(self.account_file) or self.account_file
            )
            context = await set_init_script(context)
            page = await context.new_page()
            page.set_default_timeout(60000)

            wechat_logger.info(_msg("📰", f"开始存公众号草稿: {self.title[:40]}"))
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if not await _is_logged_in(page):
                raise RuntimeError("微信公众号登录态失效，请重新扫码登录")
            token = extract_token(page.url)
            if not token:
                raise RuntimeError("未从公众号后台 URL 提取到 token，无法打开编辑页")
            await page.goto(
                "https://mp.weixin.qq.com" + EDITOR_PATH.format(token=token),
                wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            if not await _is_logged_in(page):
                raise RuntimeError("微信公众号登录态失效，请重新扫码登录")

            await self._fill_editor(page, body_html, body_images)
            await self._fill_cover_and_digest(page, cover)
            await self._save_draft(page)
        finally:
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
