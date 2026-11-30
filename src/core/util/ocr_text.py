"""EasyOCR 共享实例

模型加载慢且占内存，各模块统一从这里取同一个 Reader，
并用 ocr_reader_lock 串行化识别调用。
中英混合模型用于中文截图，纯英文/数字图片（音游成绩图等）用英文模型更准。
"""
import threading

import easyocr

_reader: easyocr.Reader | None = None
_latin_reader: easyocr.Reader | None = None
_init_lock = threading.Lock()

ocr_reader_lock = threading.Lock()


def get_ocr_reader() -> easyocr.Reader:
    """获取全局共享的 EasyOCR Reader，首次调用时初始化"""
    global _reader
    if _reader is None:
        with _init_lock:
            if _reader is None:
                _reader = easyocr.Reader(['en', 'ch_sim'], gpu=True, verbose=False)
    return _reader


def get_latin_ocr_reader() -> easyocr.Reader:
    """纯英文/数字图片（如音游成绩图）用英文模型，准确率明显高于中英混合模型"""
    global _latin_reader
    if _latin_reader is None:
        with _init_lock:
            if _latin_reader is None:
                _latin_reader = easyocr.Reader(['en'], gpu=True, verbose=False)
    return _latin_reader
