#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF → Markdown / EPUB 转换工具
使用火山引擎 OCRPdf API (v3) 将扫描版 PDF 转为 Markdown，再转为 EPUB。

用法:
    python pdf2epub.py input.pdf
    python pdf2epub.py input.pdf --output output.epub
    python pdf2epub.py input.pdf --md-only
    python pdf2epub.py input.pdf --format md
    python pdf2epub.py input.pdf --title "我的书名"

环境变量:
    VOLC_ACCESSKEY  - 火山引擎 Access Key
    VOLC_SECRETKEY  - 火山引擎 Secret Key

也可以在脚本同目录下创建 volc_config.json:
    {"access_key": "YOUR_AK", "secret_key": "YOUR_SK"}
"""

import argparse
import base64
import io
import json
import os
import sys
import time
from pathlib import Path

# ============================================================
# 第三方依赖检查
# ============================================================

def check_dependencies():
    """检查并提示缺失的依赖包"""
    missing = []
    try:
        import pikepdf
    except ImportError:
        missing.append("pikepdf")
    try:
        import ebooklib
    except ImportError:
        missing.append("ebooklib")
    try:
        import markdown as md_lib
    except ImportError:
        missing.append("markdown")
    try:
        from volcengine.visual.VisualService import VisualService
    except ImportError:
        missing.append("volcengine")

    if missing:
        print(f"[错误] 缺少以下依赖包: {', '.join(missing)}")
        print(f"  请运行: pip install {' '.join(missing)}")
        sys.exit(1)

check_dependencies()

import pikepdf
import markdown as md_lib
from ebooklib import epub
from volcengine.visual.VisualService import VisualService

# ============================================================
# 常量
# ============================================================

# 每次 API 请求最大页数 (API 最大支持 300，但为稳定性设为 50)
MAX_PAGES_PER_CHUNK = 50

# 单次 base64 上传大小限制约 8MB，原始文件约 6MB
MAX_RAW_SIZE_FOR_PAGING = 6 * 1024 * 1024  # 6MB

# 配置文件名
CONFIG_FILENAME = "volc_config.json"

# ============================================================
# 工具函数
# ============================================================

def load_credentials():
    """
    按优先级加载火山引擎 AK/SK:
      1. 环境变量 VOLC_ACCESSKEY / VOLC_SECRETKEY
      2. 脚本同目录下的 volc_config.json
      3. 用户主目录下的 ~/.volc_config.json
    """
    # 优先从环境变量读取
    ak = os.environ.get("VOLC_ACCESSKEY", "").strip()
    sk = os.environ.get("VOLC_SECRETKEY", "").strip()
    if ak and sk:
        return ak, sk

    # 尝试从配置文件读取
    script_dir = Path(__file__).resolve().parent
    config_paths = [
        script_dir / CONFIG_FILENAME,
        Path.home() / f".{CONFIG_FILENAME}",
    ]

    for config_path in config_paths:
        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                ak = cfg.get("access_key", "").strip()
                sk = cfg.get("secret_key", "").strip()
                if ak and sk:
                    print(f"[信息] 从 {config_path} 加载凭证")
                    return ak, sk
            except Exception as e:
                print(f"[警告] 读取配置文件 {config_path} 失败: {e}")

    # 都没找到，报错退出
    print("[错误] 未找到火山引擎 AK/SK 凭证。请通过以下方式之一配置:")
    print("  1. 设置环境变量 VOLC_ACCESSKEY 和 VOLC_SECRETKEY")
    print(f'  2. 创建配置文件 {script_dir / CONFIG_FILENAME}:')
    print('     {"access_key": "YOUR_AK", "secret_key": "YOUR_SK"}')
    sys.exit(1)


def get_pdf_page_count(pdf_path: str) -> int:
    """获取 PDF 总页数"""
    with pikepdf.open(pdf_path) as pdf:
        return len(pdf.pages)


def split_pdf_to_chunks(pdf_path: str, chunk_size: int = MAX_PAGES_PER_CHUNK):
    """
    将 PDF 按 chunk_size 页拆分，返回 [(start_page, end_page, pdf_bytes), ...] 列表。
    start_page 和 end_page 均为 0-indexed (含)。
    每个 chunk 的 PDF 数据以 bytes 形式返回（内存中，不写临时文件）。
    """
    chunks = []
    with pikepdf.open(pdf_path) as src_pdf:
        total_pages = len(src_pdf.pages)
        for start in range(0, total_pages, chunk_size):
            end = min(start + chunk_size, total_pages) - 1  # 含，0-indexed
            # 创建新的 PDF，只包含当前 chunk 的页面
            chunk_pdf = pikepdf.Pdf.new()
            for page_idx in range(start, end + 1):
                chunk_pdf.pages.append(src_pdf.pages[page_idx])

            # 写入内存
            buf = io.BytesIO()
            chunk_pdf.save(buf)
            chunk_bytes = buf.getvalue()
            buf.close()
            chunk_pdf.close()

            chunks.append((start, end, chunk_bytes))

    return chunks


def init_visual_service(ak: str, sk: str) -> VisualService:
    """初始化火山引擎 VisualService (OCRPdf 接口已内置于 SDK)"""
    visual_service = VisualService()
    visual_service.set_ak(ak)
    visual_service.set_sk(sk)

    # OCRPdf 接口 SDK 已内置，无需注册

    return visual_service


def call_parse_document_api(visual_service: VisualService, pdf_bytes: bytes,
                             page_start: int = 0, page_num: int = 50,
                             max_retries: int = 3, retry_delay: float = 5.0) -> dict:
    """
    调用火山引擎 OCRPdf API，返回原始 JSON 响应。
    使用 visual_service.ocr_pdf(form) 方法，支持 page_start/page_num 分页。
    支持重试机制。

    参数:
        pdf_bytes: PDF 文件的原始 bytes
        page_start: 起始页码 (0-indexed)
        page_num: 本次解析的页数，最大 300
        max_retries: 最大重试次数
        retry_delay: 重试间隔秒数
    """
    pdf_base64 = base64.b64encode(pdf_bytes).decode("utf-8")

    form = {
        "image_base64": pdf_base64,
        "version": "v3",
        "page_start": page_start,
        "page_num": page_num,
        "table_mode": "markdown",
        "filter_header": "true",
    }

    for attempt in range(1, max_retries + 1):
        try:
            resp = visual_service.ocr_pdf(form)
            return resp
        except Exception as e:
            if attempt < max_retries:
                print(f"  [警告] API 调用失败 (第 {attempt} 次)，{retry_delay}s 后重试: {e}")
                time.sleep(retry_delay)
            else:
                raise RuntimeError(f"API 调用失败，已重试 {max_retries} 次: {e}") from e


def extract_markdown_from_response(resp: dict) -> str:
    """
    从 OCRPdf API 响应中提取 Markdown 内容。
    响应格式: {"code": 10000, "data": {"markdown": "...", "detail": "..."}, "message": "ok"}
    """
    # 检查响应状态
    code = resp.get("code", -1)
    if code != 10000:
        msg = resp.get("message", "未知错误")
        raise RuntimeError(f"API 返回错误: code={code}, message={msg}\n完整响应: {json.dumps(resp, ensure_ascii=False, indent=2)[:2000]}")

    data = resp.get("data", {})

    # OCRPdf v3 响应: data["markdown"] 包含完整的 Markdown 字符串
    if isinstance(data, dict) and "markdown" in data:
        md = data["markdown"]
        if isinstance(md, str) and md.strip():
            return md

    # 兜底：打印响应结构帮助调试
    print("[警告] 无法从响应中提取 Markdown，将打印响应结构以便调试:")
    debug_resp = _truncate_for_debug(resp)
    print(json.dumps(debug_resp, ensure_ascii=False, indent=2))
    raise RuntimeError("无法从 API 响应中提取 Markdown 内容，请检查上方响应结构")


def _truncate_for_debug(obj, max_str_len=200):
    """截断过长的字符串字段，方便调试"""
    if isinstance(obj, dict):
        return {k: _truncate_for_debug(v, max_str_len) for k, v in obj.items()}
    elif isinstance(obj, list):
        if len(obj) > 5:
            return [_truncate_for_debug(x, max_str_len) for x in obj[:3]] + [f"... 共 {len(obj)} 项"]
        return [_truncate_for_debug(x, max_str_len) for x in obj]
    elif isinstance(obj, str) and len(obj) > max_str_len:
        return obj[:max_str_len] + f"... (共 {len(obj)} 字符)"
    return obj


# ============================================================
# 核心处理流程
# ============================================================

def process_pdf_to_markdown(pdf_path: str, visual_service: VisualService,
                             chunk_size: int = MAX_PAGES_PER_CHUNK) -> str:
    """
    主处理函数：读取 PDF → 调用 API → 拼接 Markdown

    策略:
      - 如果 PDF 文件 < 6MB (base64 后 < 8MB)，直接发送整个文件，
        用 page_start/page_num 参数分页解析，无需拆分文件。
      - 如果 PDF 文件 ≥ 6MB，用 pikepdf 拆分为小块后分别上传。
    """
    total_pages = get_pdf_page_count(pdf_path)
    file_size = os.path.getsize(pdf_path)
    file_size_mb = file_size / (1024 * 1024)
    print(f"[信息] PDF 总页数: {total_pages}, 文件大小: {file_size_mb:.1f} MB")

    if file_size < MAX_RAW_SIZE_FOR_PAGING:
        # ---- 小文件策略: 直接发送整个 PDF，用 page_start/page_num 分页 ----
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        if total_pages <= chunk_size:
            # 页数少，一次搞定
            print(f"[信息] 小文件且页数 ≤ {chunk_size}，单次请求处理")
            print(f"  正在调用 API (第 1-{total_pages} 页)...")
            start_time = time.time()
            resp = call_parse_document_api(visual_service, pdf_bytes,
                                           page_start=0, page_num=total_pages)
            elapsed = time.time() - start_time
            print(f"  API 返回成功，耗时 {elapsed:.1f}s")
            return extract_markdown_from_response(resp)

        # 页数多，分批用 page_start/page_num
        total_chunks = (total_pages + chunk_size - 1) // chunk_size
        print(f"[信息] 小文件但页数多，通过 page_start/page_num 分 {total_chunks} 批处理")

        all_markdown = []
        for i in range(total_chunks):
            page_start = i * chunk_size
            page_num = min(chunk_size, total_pages - page_start)
            print(f"\n[进度] 处理第 {i + 1}/{total_chunks} 批 "
                  f"(第 {page_start + 1}-{page_start + page_num} 页)...")

            start_time = time.time()
            resp = call_parse_document_api(visual_service, pdf_bytes,
                                           page_start=page_start, page_num=page_num)
            elapsed = time.time() - start_time
            print(f"  API 返回成功，耗时 {elapsed:.1f}s")

            md_content = extract_markdown_from_response(resp)
            all_markdown.append(md_content)
            print(f"  提取到 Markdown: {len(md_content)} 字符")

            if i < total_chunks - 1:
                print(f"  等待 2s 避免限流...")
                time.sleep(2)

        combined_md = "\n\n---\n\n".join(all_markdown)
        print(f"\n[信息] 所有批次处理完成，合并后 Markdown 共 {len(combined_md)} 字符")
        return combined_md

    else:
        # ---- 大文件策略: 用 pikepdf 拆分后分别上传 ----
        chunks = split_pdf_to_chunks(pdf_path, chunk_size)
        total_chunks = len(chunks)
        print(f"[信息] 大文件 (≥ 6MB)，已拆分为 {total_chunks} 个块")

        all_markdown = []
        for i, (start, end, chunk_bytes) in enumerate(chunks, 1):
            chunk_size_mb = len(chunk_bytes) / (1024 * 1024)
            chunk_pages = end - start + 1
            print(f"\n[进度] 处理第 {i}/{total_chunks} 块 "
                  f"(第 {start + 1}-{end + 1} 页, {chunk_size_mb:.1f} MB)...")

            start_time = time.time()
            resp = call_parse_document_api(visual_service, chunk_bytes,
                                           page_start=0, page_num=chunk_pages)
            elapsed = time.time() - start_time
            print(f"  API 返回成功，耗时 {elapsed:.1f}s")

            md_content = extract_markdown_from_response(resp)
            all_markdown.append(md_content)
            print(f"  提取到 Markdown: {len(md_content)} 字符")

            if i < total_chunks:
                print(f"  等待 2s 避免限流...")
                time.sleep(2)

        combined_md = "\n\n---\n\n".join(all_markdown)
        print(f"\n[信息] 所有块处理完成，合并后 Markdown 共 {len(combined_md)} 字符")
        return combined_md


def markdown_to_epub(md_content: str, epub_path: str, title: str = "文档",
                      author: str = "pdf2epub", language: str = "zh-CN"):
    """
    将 Markdown 内容转换为 EPUB 文件。
    使用 ebooklib 和 markdown 库。
    """
    # Markdown → HTML
    html_content = md_lib.markdown(
        md_content,
        extensions=[
            "markdown.extensions.tables",
            "markdown.extensions.fenced_code",
            "markdown.extensions.toc",
            "markdown.extensions.sane_lists",
        ]
    )

    # 创建 EPUB
    book = epub.EpubBook()

    # 元数据
    book.set_identifier(f"pdf2epub-{int(time.time())}")
    book.set_title(title)
    book.set_language(language)
    book.add_author(author)

    # CSS 样式
    style = epub.EpubItem(
        uid="style",
        file_name="style/default.css",
        media_type="text/css",
        content="""
body {
    font-family: "Noto Serif CJK SC", "Source Han Serif SC", "SimSun", serif;
    line-height: 1.8;
    margin: 1em;
    color: #333;
}
h1, h2, h3, h4, h5, h6 {
    color: #1a1a1a;
    margin-top: 1.5em;
    margin-bottom: 0.5em;
}
h1 { font-size: 1.8em; border-bottom: 2px solid #333; padding-bottom: 0.3em; }
h2 { font-size: 1.5em; border-bottom: 1px solid #999; padding-bottom: 0.2em; }
h3 { font-size: 1.3em; }
p { margin: 0.8em 0; text-indent: 0; }
table {
    border-collapse: collapse;
    width: 100%;
    margin: 1em 0;
    font-size: 0.9em;
}
th, td {
    border: 1px solid #ccc;
    padding: 0.5em;
    text-align: left;
}
th { background-color: #f5f5f5; font-weight: bold; }
code {
    background-color: #f4f4f4;
    padding: 0.2em 0.4em;
    border-radius: 3px;
    font-size: 0.9em;
}
pre {
    background-color: #f4f4f4;
    padding: 1em;
    border-radius: 5px;
    overflow-x: auto;
}
blockquote {
    border-left: 4px solid #ddd;
    margin: 1em 0;
    padding: 0.5em 1em;
    color: #666;
}
hr {
    border: none;
    border-top: 1px solid #ddd;
    margin: 2em 0;
}
img { max-width: 100%; height: auto; }
""".encode("utf-8")
    )
    book.add_item(style)

    # 按照分隔符（---）或 h1/h2 将内容拆分为章节
    chapters = _split_markdown_to_chapters(md_content)

    epub_chapters = []
    toc_items = []

    for idx, (ch_title, ch_md) in enumerate(chapters, 1):
        ch_html = md_lib.markdown(
            ch_md,
            extensions=[
                "markdown.extensions.tables",
                "markdown.extensions.fenced_code",
                "markdown.extensions.sane_lists",
            ]
        )

        # 用 <h1> 标题 + 正文 HTML 组成 body 内容
        body_html = f"<h1>{ch_title}</h1>\n{ch_html}"

        chapter = epub.EpubHtml(
            title=ch_title,
            file_name=f"chapter_{idx:03d}.xhtml",
            lang=language,
        )
        # ebooklib 需要 bytes 类型的完整 XHTML 内容
        chapter.set_content(
            f'<html xmlns="http://www.w3.org/1999/xhtml">'
            f"<head><title>{ch_title}</title>"
            f'<link rel="stylesheet" type="text/css" href="style/default.css"/>'
            f"</head><body>{body_html}</body></html>"
        )
        chapter.add_item(style)
        book.add_item(chapter)
        epub_chapters.append(chapter)
        toc_items.append(epub.Link(f"chapter_{idx:03d}.xhtml", ch_title, f"ch{idx}"))

    # 目录
    book.toc = toc_items

    # 添加默认的 NCX 和 Nav
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    # 阅读顺序
    book.spine = ["nav"] + epub_chapters

    # 写入 EPUB 文件
    epub.write_epub(epub_path, book, {})
    print(f"[信息] EPUB 已保存: {epub_path}")


def _split_markdown_to_chapters(md_content: str, max_chapter_chars: int = 50000):
    """
    将 Markdown 内容拆分为章节。
    策略:
      1. 优先按 # 一级标题拆分
      2. 如果没有一级标题，按 --- 分隔符拆分
      3. 如果仍然只有一块，按 ## 二级标题拆分
      4. 最后兜底：整体作为一章
    """
    import re

    # 策略1: 按 # 一级标题拆分
    parts = re.split(r'^(# .+)$', md_content, flags=re.MULTILINE)
    if len(parts) > 2:  # parts[0] 是第一个标题前的内容
        chapters = []
        # 处理标题前的前言内容
        if parts[0].strip():
            chapters.append(("前言", parts[0].strip()))
        # 每两个元素一组: (标题, 内容)
        for i in range(1, len(parts), 2):
            title = parts[i].lstrip("# ").strip()
            content = parts[i + 1].strip() if i + 1 < len(parts) else ""
            if title or content:
                chapters.append((title or f"第 {len(chapters) + 1} 章", content))
        if chapters:
            return chapters

    # 策略2: 按 --- 分隔符拆分（多个 chunk 合并时的分隔）
    hr_parts = re.split(r'\n---\n', md_content)
    if len(hr_parts) > 1:
        chapters = []
        for idx, part in enumerate(hr_parts, 1):
            part = part.strip()
            if not part:
                continue
            # 尝试从内容开头提取标题
            title = f"第 {idx} 部分"
            first_line = part.split("\n")[0].strip()
            if first_line.startswith("#"):
                title = first_line.lstrip("# ").strip()
            chapters.append((title, part))
        if chapters:
            return chapters

    # 策略3: 按 ## 二级标题拆分
    parts = re.split(r'^(## .+)$', md_content, flags=re.MULTILINE)
    if len(parts) > 2:
        chapters = []
        if parts[0].strip():
            chapters.append(("前言", parts[0].strip()))
        for i in range(1, len(parts), 2):
            title = parts[i].lstrip("# ").strip()
            content = parts[i + 1].strip() if i + 1 < len(parts) else ""
            if title or content:
                chapters.append((title or f"第 {len(chapters) + 1} 节", content))
        if chapters:
            return chapters

    # 策略4: 如果内容过长，按固定字符数拆分
    if len(md_content) > max_chapter_chars:
        chapters = []
        lines = md_content.split("\n")
        current_chunk = []
        current_len = 0
        for line in lines:
            current_chunk.append(line)
            current_len += len(line) + 1
            if current_len >= max_chapter_chars:
                idx = len(chapters) + 1
                chapters.append((f"第 {idx} 部分", "\n".join(current_chunk)))
                current_chunk = []
                current_len = 0
        if current_chunk:
            idx = len(chapters) + 1
            chapters.append((f"第 {idx} 部分", "\n".join(current_chunk)))
        return chapters

    # 兜底: 整体作为一章
    return [("正文", md_content)]


# ============================================================
# 命令行入口
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="PDF → Markdown / EPUB 转换工具 (基于火山引擎智能文档解析)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python pdf2epub.py input.pdf                     # 输出 input.epub
  python pdf2epub.py input.pdf --output book.epub  # 指定输出文件名
  python pdf2epub.py input.pdf --md-only           # 只输出 Markdown
  python pdf2epub.py input.pdf --format md         # 同上，只输出 Markdown
  python pdf2epub.py input.pdf --title "我的书"     # 指定 EPUB 书名
        """,
    )

    parser.add_argument("input", help="输入 PDF 文件路径")
    parser.add_argument("-o", "--output", help="输出文件路径 (默认与输入同名，扩展名改为 .epub 或 .md)")
    parser.add_argument("-f", "--format", choices=["epub", "md"], default="epub",
                        help="输出格式: epub 或 md (默认: epub)")
    parser.add_argument("--md-only", action="store_true",
                        help="仅输出 Markdown 文件 (等同于 --format md)")
    parser.add_argument("--title", default=None,
                        help="EPUB 书名 (默认使用 PDF 文件名)")
    parser.add_argument("--author", default="pdf2epub",
                        help="EPUB 作者 (默认: pdf2epub)")
    parser.add_argument("--language", default="zh-CN",
                        help="EPUB 语言 (默认: zh-CN)")
    parser.add_argument("--chunk-size", type=int, default=MAX_PAGES_PER_CHUNK,
                        help=f"每次 API 请求的最大页数 (默认: {MAX_PAGES_PER_CHUNK}, 最大 300)")

    return parser.parse_args()


def main():
    args = parse_args()

    # 输入文件检查
    input_path = Path(args.input).resolve()
    if not input_path.exists():
        print(f"[错误] 输入文件不存在: {input_path}")
        sys.exit(1)
    if not input_path.suffix.lower() == ".pdf":
        print(f"[警告] 输入文件不是 .pdf 格式: {input_path.suffix}")

    # 确定输出格式
    output_md_only = args.md_only or args.format == "md"

    # 确定输出路径
    if args.output:
        output_path = Path(args.output).resolve()
    else:
        ext = ".md" if output_md_only else ".epub"
        output_path = input_path.with_suffix(ext)

    # 书名
    title = args.title or input_path.stem

    # Chunk 大小
    chunk_size = min(args.chunk_size, 300)  # API 最大支持 300 页/次

    print("=" * 60)
    print("  PDF → Markdown / EPUB 转换工具")
    print("=" * 60)
    print(f"  输入文件:   {input_path}")
    print(f"  输出文件:   {output_path}")
    print(f"  输出格式:   {'Markdown' if output_md_only else 'EPUB'}")
    print(f"  书名:       {title}")
    print(f"  分块大小:   {chunk_size} 页/块")
    print("=" * 60)

    # 加载凭证
    ak, sk = load_credentials()
    print(f"[信息] AK: {ak[:4]}****{ak[-4:]}")

    # 初始化 API 服务
    visual_service = init_visual_service(ak, sk)

    # 处理 PDF → Markdown
    print(f"\n{'=' * 40}")
    print("  开始处理 PDF...")
    print(f"{'=' * 40}")
    start_time = time.time()

    md_content = process_pdf_to_markdown(str(input_path), visual_service, chunk_size=chunk_size)

    total_time = time.time() - start_time
    print(f"\n[信息] PDF 解析完成，总耗时 {total_time:.1f}s")

    # 保存 Markdown
    md_path = output_path.with_suffix(".md") if not output_md_only else output_path
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_content)
    print(f"[信息] Markdown 已保存: {md_path}")

    # 如果需要 EPUB
    if not output_md_only:
        print(f"\n{'=' * 40}")
        print("  转换为 EPUB...")
        print(f"{'=' * 40}")

        epub_path = str(output_path) if output_path.suffix.lower() == ".epub" else str(output_path.with_suffix(".epub"))

        markdown_to_epub(
            md_content,
            epub_path,
            title=title,
            author=args.author,
            language=args.language,
        )

        # 同时也保存 Markdown（方便后续编辑）
        if md_path != output_path:
            print(f"[信息] Markdown 副本: {md_path}")

    print(f"\n{'=' * 60}")
    print("  ✅ 转换完成!")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
