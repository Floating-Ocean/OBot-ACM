import base64

from src.core.bot.decorator import command, module
from src.core.bot.message import RobotMessage
from src.core.lib.six_characters_game_best50 import B50Result, read_b50
from src.core.util.output_cache import get_cached_prefix
from src.core.util.tools import download_img, fetch_url_json, get_simple_qrcode, png2jpg

_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


def _pick_image_attachment(message: RobotMessage):
    """取消息里（含引用消息）的第一张图片"""
    attachments = getattr(message, "attachments", None) or []
    for attach in attachments:
        if str(getattr(attach, "content_type", "")).startswith("image"):
            return attach
    for attach in attachments:  # 有些客户端不上报 content_type
        url = str(getattr(attach, "url", "") or "").split("?")[0].lower()
        if url.endswith(_IMAGE_SUFFIXES):
            return attach
    return None


def _format_result(result: B50Result) -> str:
    conversion = result.conversion
    header = result.header

    lines = ["[六字游戏] B50 -> B30", ""]
    if result.problems:
        lines.append("识别校验未通过，以下结果可能不准，建议重新上传原图。")
        lines.append("")

    new_ptt_tip = (f"（图注 {header.max_potential:.5f}）"
                   if result.problems and header.max_potential is not None else "")
    lines.append(f"现 B50 PTT: {conversion.new_ptt:.5f}{new_ptt_tip}")
    lines.append(f"旧 B30 PTT: {conversion.old_ptt:.5f}")
    lines.append(f"Best10 Avg: {conversion.b10_avg:.5f}")
    lines.append(f"Best30 Avg: {conversion.b30_avg:.5f}")
    lines.append(f"Best50 Avg: {conversion.b50_avg:.5f}")
    missing = result.missing_indices()
    if missing:
        lines.append("")
        lines.append(f"识别到 {result.recognised_count()}/50 首")
        lines.append(f"有 {len(missing)} 格未识别到单曲 PTT，已按 0 计算")

    ranked = result.ranked_cells()
    if ranked:
        lines.append("")
        lines.append("Best10 Potentials:")
        for position, cell in enumerate(ranked[:10], 1):
            constant = f"{cell.constant:.1f}" if cell.constant is not None else "?"
            clear_type = cell.clear_type or "?"
            lines.append(f"{position:2d}. {constant} > {cell.ptt:.4f}  {clear_type}")

    if result.problems:
        lines.append("")
        lines.append("识别校验：")
        lines.extend(f"- {problem}" for problem in result.problems)

    return "\n".join(lines)


@command(tokens=["arcb50"])
def reply_arc_b50(message: RobotMessage):
    """识别 Best50 成绩图并换算新旧 Potential"""
    attach = _pick_image_attachment(message)
    if attach is None:
        message.reply("[六字游戏] 请将 Yurisaki 的 Best50 成绩图与指令发送在同一条消息中，"
                      "或引用一张带成绩图的消息后再发送 /arcb50\n\n"
                      "移动端可长按编辑框进入全屏输入模式以附加图片", modal_words=False)
        return

    message.reply("[六字游戏] 正在识别 Best50 成绩图，请稍等")

    cached_prefix = get_cached_prefix("Arc-B50")
    image_path = f"{cached_prefix}.png"

    try:
        if not download_img(str(getattr(attach, "url", "") or ""), image_path):
            message.reply("[六字游戏] 成绩图下载失败，请稍后重试", modal_words=False)
            return
        result = read_b50(image_path)
    except ValueError as e:
        message.reply(f"[六字游戏] {e}", modal_words=False)
        return
    except Exception as e:
        message.report_exception("Rhythm-Game", e)
        return

    message.reply(_format_result(result), modal_words=False)


@command(tokens=["arcapk", "616sb", "guymygo"])
def reply_arc_apk(message: RobotMessage):
    """神秘小功能"""
    endpoint_url = b'XmoUNb2=|CcV%K>aA_`VZ+B^OZ!TkRZ7+9aVqtJ;FLPybc4aSfbYXO9V=rQ9ZZBbSV_{`sFJW+N'
    data = fetch_url_json(base64.b85decode(endpoint_url).decode(),
                          method='GET', accept_codes=[200])
    if not data['success']:
        message.reply("[六字游戏] 安装包获取失败，请稍后重试")
        return
    url = data['value']['url']
    version = data['value']['version']

    cached_prefix = get_cached_prefix('QRCode-Generator')
    qr_img = get_simple_qrcode(url)
    qr_img.save(f"{cached_prefix}.png")

    message.reply(f"[六字游戏] C版安装包 v{version}\n\n"
                  f"{url}", png2jpg(f"{cached_prefix}.png"), modal_words=False)


@module(
    name="Rhythm-Game",
    version="v1.0.0"
)
def register_module():
    pass
