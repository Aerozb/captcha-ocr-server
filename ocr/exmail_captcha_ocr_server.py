import base64
import binascii
import io
import json
import math
import os
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOST = "127.0.0.1"
PORT = 17898
HEALTH_PATH = "/"
OCR_PATH = "/ocr"
MAX_REQUEST_BYTES = 2 * 1024 * 1024
CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class RequestError(ValueError):
    """可直接映射为 HTTP 客户端错误的请求异常。"""

    def __init__(self, status, message, *, close_connection=False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.close_connection = close_connection


class InvalidImageError(ValueError):
    """请求内容能完成 base64 解码，但不是 Pillow 可读取的图片。"""


# Small captcha images use numpy character localization instead of full-page detection.
# Limit inference threads to avoid coordination overhead on small tensors.
REC_THREADS = min(4, os.cpu_count() or 4)


def _tune_onnxruntime():
    """Force thread count and disable spin-waiting on every ONNX session.

    ORT intra-op worker threads busy-wait for their next task by default. We run
    three sessions per request (ddddocr default, ddddocr beta, RapidOCR
    recognition), so while one is inferring the other two keep spinning and
    steal the cores it needs. Disabling spin-waiting reduces idle CPU work.

    ddddocr constructs its InferenceSession internally and exposes no way to
    pass session options, so wrapping the constructor is the only hook. Done
    before ddddocr/rapidocr are imported so it applies to their models too.
    """
    try:
        import onnxruntime as ort
    except Exception:
        return

    real_session = ort.InferenceSession

    class TunedSession(real_session):
        def __init__(self, path_or_bytes, sess_options=None, providers=None, **kwargs):
            options = sess_options or ort.SessionOptions()
            try:
                options.intra_op_num_threads = REC_THREADS
                options.inter_op_num_threads = 1
                options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:
                options = sess_options
            if providers is None:
                providers = ["CPUExecutionProvider"]
            super().__init__(path_or_bytes, sess_options=options, providers=providers, **kwargs)

    ort.InferenceSession = TunedSession


_tune_onnxruntime()

import ddddocr  # noqa: E402  (must follow _tune_onnxruntime)
import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageEnhance, UnidentifiedImageError  # noqa: E402

try:
    from rapidocr_onnxruntime import RapidOCR
except Exception:
    RapidOCR = None


def _make_rapid():
    if RapidOCR is None:
        return None
    try:
        return RapidOCR(
            intra_op_num_threads=REC_THREADS,
            det_use_cuda=False,
            rec_use_cuda=False,
            cls_use_cuda=False,
        )
    except Exception:
        try:
            return RapidOCR(intra_op_num_threads=REC_THREADS)
        except Exception:
            return RapidOCR()


OCR = ddddocr.DdddOcr(show_ad=False)
OCR_BETA = ddddocr.DdddOcr(show_ad=False, beta=True)
RAPID = _make_rapid()
CONFUSIONS = str.maketrans({"0": "o", "O": "o", "9": "g"})

# The two ddddocr models and the RapidOCR batch are independent ONNX sessions and
# release the GIL during inference, so overlapping them hides the cheaper one.
POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ocr")


def clean_text(text):
    """只保留 ASCII 字母数字。

    不能用 str.isalnum()：它对任意 Unicode 字母数字都返回 True，所以西里尔、
    中文、希腊字符都能混进来。实测 rapidocr 的字符集确实会吐出这类字符
    （例：把一个 x 识别成西里尔 һ U+04BB），结果是服务端自认为给出了 4 字符
    答案，而油猴脚本用 /[^0-9a-zA-Z]/ 一过滤就只剩 3 个字符被判为无效。
    更麻烦的是大小写还原是按位置对齐的，串里混入会被下游剥掉的字符会让
    整个对齐错位。这里提前过滤掉，服务端和客户端的字符集就一致了。
    """
    return "".join(ch for ch in str(text or "") if ch.isascii() and ch.isalnum())[:6]


def signal_text(text):
    return clean_text(text).replace("0", "O").replace("9", "g")


def identity_char(char):
    return {"0": "o", "O": "o", "9": "g"}.get(char, char).lower()


def identity(text):
    return clean_text(text).translate(CONFUSIONS).lower()


def same_identity(left, right):
    return len(left) == len(right) and identity(left) == identity(right)


def case_variants(text):
    pools = []
    for ch in clean_text(text)[:4]:
        if ch.isalpha():
            lower = ch.lower()
            upper = ch.upper()
            pools.append([lower] if lower == upper else [lower, upper])
        else:
            pools.append([ch])
    result = [""]
    for pool in pools:
        result = [prefix + ch for prefix in result for ch in pool]
    return result


def add_candidate(candidates, value):
    value = clean_text(value)[:4]
    if len(value) == 4 and value not in candidates:
        candidates.append(value)


def flip_cost(position, base_char, crop_texts):
    """改掉第 position 位的大小写，要付多大代价。

    代价 = 该位 crop 证据的强度。证据强(置信度高)就不该动它，证据弱或
    无效就优先翻转。这样排序只依赖每张图自己的证据，不引入拿少量标注
    拟合出来的全局先验。

    关键：必须先确认 crop 认出的就是该位那个字母，否则不算证据。实测
    live_03 第3位 crop 给的是 "HM"(两个字符)、第4位是 "V"(字母都不对)，
    这些不是「该位是小写」的证据，只是识别失败；若按置信度计入代价，
    反而会把真正该翻转的位锁死。
    """
    if position >= len(crop_texts):
        return 0.0
    crop_text, confidence = crop_texts[position]
    crop_char = crop_text[:1]
    if len(crop_text) != 1 or identity_char(crop_char) != identity_char(base_char):
        return 0.0
    return float(confidence)


def order_variants(variants, anchor, crop_texts):
    """把大小写变体按「最可能是真值」排序。

    脚本每页最多提交 5 次(maxSubmitAttemptsPerPage)，每次换一个候选，所以
    候选顺序直接决定成功率。原来这里是 RNG.shuffle 随机洗牌，等于放弃排序,
    实测真值常被排到第 10/11/15 位，5 次重试根本吃不到。

    排序规则：先按与 anchor(当前最优猜测)的汉明距离升序 —— 实测真值与
    anchor 的距离全是 1~2，距离 1 只有 4 个变体，所以真值会很靠前。同距离
    内按「翻转代价」升序，即先翻证据最弱的位。
    """
    def key(variant):
        diff = [i for i in range(min(len(variant), len(anchor))) if variant[i] != anchor[i]]
        cost = sum(flip_cost(i, anchor[i], crop_texts) for i in diff)
        # 代价为主、距离为辅：证据都无效时翻两位可能比翻一个有强证据的位更该优先
        return (cost, len(diff))

    return sorted(variants, key=key)


def rapid_texts(image_bytes):
    """Whole-line reading via RapidOCR's full detect-then-recognise pipeline.

    Kept only so the benchmark scripts in .local/ can still measure the old path.
    The server uses rapid_pass(), which skips detection; see the note there.
    """
    if RAPID is None:
        return []
    try:
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        result, _elapsed = RAPID(np.array(image))
        if not result:
            return []
        values = [clean_text(item[1]) for item in result if len(item) >= 2]
        joined = clean_text("".join(values))
        output = []
        if len(joined) >= 4:
            output.append(joined[:4])
        for value in values:
            if len(value) >= 4:
                output.append(value[:4])
        return output
    except Exception:
        return []


def mask_for(image):
    array = np.array(image.convert("RGB")).astype(np.int16)
    max_channel = array.max(axis=2)
    min_channel = array.min(axis=2)
    saturation = max_channel - min_channel
    return ((saturation > 20) & (max_channel < 250)) | (min_channel < 210)


def split_boxes(image, count=4):
    if not isinstance(count, int) or count < 1:
        return []
    mask = mask_for(image)
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return []
    centers = np.linspace(xs.min(), xs.max(), count + 2)[1:-1]
    labels = None
    for _ in range(30):
        labels = np.argmin(np.abs(xs[:, None] - centers[None, :]), axis=1)
        new_centers = np.array([np.mean(xs[labels == i]) if np.any(labels == i) else centers[i] for i in range(count)])
        if np.max(np.abs(new_centers - centers)) < 0.1:
            break
        centers = new_centers
    if labels is None or any(not np.any(labels == index) for index in range(count)):
        return []
    boxes = []
    for index in np.argsort(centers):
        points = labels == index
        x = xs[points]
        y = ys[points]
        pad = 5
        boxes.append(
            (
                max(0, int(x.min()) - pad),
                max(0, int(y.min()) - pad),
                min(image.width, int(x.max()) + 1 + pad),
                min(image.height, int(y.max()) + 1 + pad),
            )
        )
    return boxes


def char_canvas(image, box):
    """A character box centred on a fixed white canvas, as the recogniser expects."""
    crop = image.crop(box)
    canvas = Image.new("RGB", (64, 64), "white")
    crop.thumbnail((56, 56))
    canvas.paste(crop, ((64 - crop.width) // 2, (64 - crop.height) // 2))
    return np.array(canvas)


def rapid_pass(image, length=4):
    """Whole-line and per-character readings in a single recognition batch.

    Replaces RapidOCR's detect-then-recognise pipeline. Detection cost ~478 ms
    per image and, worse, found no text at all on 25 of our 70 samples, leaving
    the case-restoration logic with no signal. Cropping to the ink bounding box
    that split_boxes() already computes feeds the recogniser directly and reads
    61 of 70 - more coverage, ~19x cheaper.

    The line crop and the four character crops go in one text_rec() call. Every
    input is zero-padded to the same width regardless (max_wh_ratio has a floor
    of rec_image_shape[2]/rec_image_shape[1]), so batching them together yields
    byte-identical text and confidences to calling them separately, one less
    session round-trip.

    Returns (rapid_list, crop_texts) matching the old rapid_texts() /
    rapid_crop_texts() shapes.
    """
    if RAPID is None:
        return [], []
    try:
        boxes = split_boxes(image, length)
        if not boxes:
            return [], []
        line_box = (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )
        batch = [np.array(image.crop(line_box))]
        batch.extend(char_canvas(image, box) for box in boxes)

        result, _elapsed = RAPID.text_rec(batch)
        line_text = clean_text(result[0][0])
        rapid_list = [line_text[:length]] if len(line_text) >= length else []
        crop_texts = [(signal_text(text), float(confidence)) for text, confidence in result[1:]]
        return rapid_list, crop_texts
    except Exception:
        return [], []


def align_signal(base, text):
    text = signal_text(text)
    n = len(base)
    m = len(text)
    scores = [[0] * (m + 1) for _ in range(n + 1)]
    backtrack = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        scores[i][0] = scores[i - 1][0] - 2
        backtrack[i][0] = "up"
    for j in range(1, m + 1):
        scores[0][j] = scores[0][j - 1] - 1
        backtrack[0][j] = "left"
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            match = 4 if identity_char(base[i - 1]) == identity_char(text[j - 1]) else -2
            options = [
                (scores[i - 1][j - 1] + match, "diag"),
                (scores[i - 1][j] - 2, "up"),
                (scores[i][j - 1] - 1, "left"),
            ]
            scores[i][j], backtrack[i][j] = max(options)
    output = [None] * n
    i = n
    j = m
    while i > 0 or j > 0:
        step = backtrack[i][j]
        if step == "diag":
            output[i - 1] = text[j - 1]
            i -= 1
            j -= 1
        elif step == "up":
            i -= 1
        else:
            j -= 1
    return output


# 这些字母的大写和小写字形基本相同，只能靠「相对其他字符的高度」区分。
# 整行识别器会把行高归一化掉，所以它对这些字母吐出的大小写**不携带任何信息**，
# 只反映模型自身的全大写倾向（实测整行把 pgbp 读成 Psbp、zSPB 读成 ZSPB、
# ynyn 读成 YIny，首字母无一例外被抬成大写）。因此这些字母一律不信整行，
# 只信逐字符 crop —— crop 是在保留相对尺寸的小图上做的，才真正含高度信息。
SAME_SHAPE_CASE = frozenset("cosuvwxzpkmnyj")

# 实测 12 张真实验证码上，crop 投大写时：
#   真值确实大写的置信度 = 0.627 0.664 0.804 0.837 0.844 0.952（最低 0.627）
#   真值其实小写的置信度 = 0.540（唯一误报，也是最高）
# 两组不重叠，阈值取 0.60 可完全分开。
SAME_SHAPE_UPPER_CONF = 0.60


def crop_votes_upper(base_char, position, crop_texts, min_conf):
    """逐字符 crop 是否以足够置信度认为该位是大写。"""
    crop_text, confidence = crop_texts[position] if position < len(crop_texts) else ("", 0.0)
    crop_char = crop_text[:1]
    return (
        len(crop_text) == 1
        and crop_char.isupper()
        and identity_char(crop_char) == base_char
        and confidence >= min_conf
    )


def trust_upper(base_char, position, crop_texts):
    """整行/引擎信号投了大写时，是否采纳。

    同形字母必须由 crop 印证，因为整行信号对它们没有鉴别力；异形字母
    （b/d/e/g/h/q/r…）整行能真正看出字形差异，沿用原有的宽松策略。
    """
    if base_char in SAME_SHAPE_CASE:
        return crop_votes_upper(base_char, position, crop_texts, SAME_SHAPE_UPPER_CONF)
    if base_char == "d":
        return crop_votes_upper(base_char, position, crop_texts, 0.45)
    return True


def apply_case_signal(output, base, signal, crop_texts):
    for index, char in enumerate(align_signal(base, signal)):
        if not char or identity_char(char) != base[index]:
            continue
        if char.isupper() and trust_upper(base[index], index, crop_texts):
            output[index] = base[index].upper()


def apply_crop_signal(output, base, crop_texts):
    for index, base_char in enumerate(base):
        if index >= len(crop_texts):
            continue
        crop_text, confidence = crop_texts[index]
        crop_char = crop_text[:1]
        if not crop_char or not crop_char.isupper() or identity_char(crop_char) != base_char:
            continue
        # 同形字母走统一的高阈值，否则这里的宽松默认值(0.25)会绕过 trust_upper
        # 的把关，把整行的全大写倾向重新放进结果。
        if base_char in SAME_SHAPE_CASE:
            threshold = SAME_SHAPE_UPPER_CONF
        elif base_char == "d":
            threshold = 0.45
        elif base_char == "f":
            threshold = 0.05
        else:
            threshold = 0.25
        if confidence >= threshold:
            output[index] = base_char.upper()


def enhanced_candidate(default, beta, rapid_list, crop_texts):
    base_source = default if len(default) == 4 else beta
    base = identity(base_source)[:4]
    if len(base) != 4:
        return ""
    output = list(base)
    for signal in [default, beta, *rapid_list]:
        apply_case_signal(output, base, signal, crop_texts)
    apply_crop_signal(output, base, crop_texts)
    return "".join(output)


def contrast_retry(image, length=4):
    """对比度增强后重读，仅用于主引擎吐不出 4 位时的兜底。

    删除线和空心描边字形会让首字符的笔画淡到主引擎直接漏读（live_05 的 'x'、
    live_12 的 'L' 都是这样丢的，输出只剩 3 位，长度检查不过、候选集为空）。
    拉高对比度后两张都能读回 4 位。

    实测 70 样本：无条件启用会让 5 张原本 4 位的样本退化成 3 位（对比度增强
    也会把相邻字符的笔画连到一起），所以只在主引擎已经失败时才试——那时没有
    可失去的东西。原本 4 位的输出一律不碰。
    """
    try:
        enhanced = ImageEnhance.Contrast(image).enhance(2.5)
        buffer = io.BytesIO()
        enhanced.save(buffer, format="PNG")
        return clean_text(OCR.classification(buffer.getvalue()))[:length]
    except Exception:
        return ""


def load_image(image_bytes):
    """解码请求图片，并把图片格式错误与后续 OCR 推理错误分开。"""
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            return source.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise InvalidImageError("image 不是可识别的图片") from exc


def choose_code(image_bytes):
    image = load_image(image_bytes)

    # Three independent ONNX sessions; each releases the GIL while inferring, so
    # running them concurrently costs about as much as the slowest one alone.
    future_default = POOL.submit(OCR.classification, image_bytes)
    future_beta = POOL.submit(OCR_BETA.classification, image_bytes)
    rapid_list, crop_texts = rapid_pass(image)
    default = clean_text(future_default.result())[:4]
    beta = signal_text(future_beta.result())[:4]

    # 两个引擎都凑不出 4 位时才走对比度兜底，代价是多一次识别（约 25ms），
    # 但此时原本的结果已经会被长度检查丢掉，没有可失去的东西。
    if len(default) != 4 and len(beta) != 4:
        retried = contrast_retry(image)
        if len(retried) == 4:
            default = retried

    candidates = []
    enhanced = enhanced_candidate(default, beta, rapid_list, crop_texts)
    add_candidate(candidates, enhanced)
    for text in rapid_list:
        add_candidate(candidates, signal_text(text))
    add_candidate(candidates, beta)
    add_candidate(candidates, default)

    base = default if len(default) == 4 else beta
    if len(base) == 4:
        upper_priority = [item for item in candidates if same_identity(base, item) and item != default]
        variants = order_variants(case_variants(base), enhanced or base, crop_texts)
        for variant in variants:
            add_candidate(candidates, variant)

        if enhanced:
            chosen = enhanced
        # RapidOCR is the best available whole-line fallback when it agrees with ddddocr on letter identity.
        elif upper_priority:
            chosen = upper_priority[0]
        elif variants:
            chosen = variants[0]
        else:
            chosen = default
    else:
        chosen = candidates[0] if candidates else default

    return chosen, candidates, default, beta


# ---------------------------------------------------------------------------
# 非 4 字符验证码路径
#
# 刻意与上面 choose_code() 那条路完全分开。那条路的大小写还原
# (restore_case / enhanced_candidate / SAME_SHAPE_UPPER_CONF=0.60) 是针对
# 腾讯邮箱的粘连空心描边字形、拿 12 张标注样本拟合出来的；改它的签名或
# 阈值就有把已验证的 4 字符行为带偏的风险，所以这里另起一份。
# ---------------------------------------------------------------------------

LENGTH_DEFAULT = 4
LENGTH_MIN = 1
# clean_text() 把结果截到 6 位，超过 6 就会静默截断，所以上限跟它对齐。
LENGTH_MAX = 6

# 同形字符对。只放大写字母和数字：实测简直了的图以大写和数字为主，
# 掺进小写只会稀释候选顺序（脚本每张图只试前几个候选）。
WIDE_CONFUSIONS = {
    "0": ("O", "Q", "D"),
    "O": ("0", "Q", "D"),
    "1": ("I", "7", "T"),
    "I": ("1", "T"),
    "6": ("G", "8"),
    "G": ("6", "C", "0"),
    "5": ("S",),
    "S": ("5",),
    "8": ("B", "6"),
    "B": ("8", "R", "E"),
    "E": ("B", "F"),
    "2": ("Z",),
    "Z": ("2",),
    "7": ("T", "1"),
    "T": ("7", "1"),
    "4": ("A",),
    "A": ("4",),
    "9": ("Q", "G"),
    "Q": ("9", "O", "0"),
    "R": ("P", "B"),
    "P": ("R",),
    "V": ("Y", "U"),
    "Y": ("V",),
    "U": ("V",),
    "W": ("V", "H", "M"),
    "H": ("W", "N", "M"),
    "M": ("N", "H", "W"),
    "N": ("M", "H"),
    "K": ("X",),
    "X": ("K",),
    "C": ("G",),
}

MAX_WIDE_CANDIDATES = 12


def flatten_on_white(image_bytes):
    """把 RGBA 验证码合成到白底，返回 (PIL 图, PNG 字节)。

    load_image() 用的是 convert("RGB")，那是**丢弃** alpha 而非合成：半透明
    像素会被当成不透明原色，得到的像素值和肉眼看到的不一致。这个站点的图是
    RGBA、alpha 最低 150，实测差异足以让整行识别失败——cap_16 白底合成后
    RapidOCR 能读出完全正确的 GKYCD，丢弃 alpha 则一个字都读不出。

    腾讯邮箱那条 4 字符路径的图是 RGB，不受影响，所以只在这里做，
    不去动 load_image()。
    """
    with Image.open(io.BytesIO(image_bytes)) as source:
        rgba = source.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        flat = Image.alpha_composite(canvas, rgba).convert("RGB")
    buffer = io.BytesIO()
    flat.save(buffer, format="PNG")
    return flat, buffer.getvalue()


# 对比度兜底档位。实测 cap_08 只在 1.8 档读出 5 位(tDLHz，字母全对仅差大小写),
# 原来固定的 2.5 档只剩 3 位。所以多档全试，把凑够长度的都收进来。
WIDE_CONTRAST_FACTORS = (1.8, 2.5, 3.5)


def wide_contrast_reads(image, length):
    """逐档提高对比度重读，返回所有长度合格的读数（去重，保持档位顺序）。"""
    reads = []
    for factor in WIDE_CONTRAST_FACTORS:
        try:
            buffer = io.BytesIO()
            ImageEnhance.Contrast(image).enhance(factor).save(buffer, format="PNG")
            enhanced = buffer.getvalue()
        except Exception:
            continue
        for engine in (OCR, OCR_BETA):
            try:
                value = clean_text(engine.classification(enhanced))[:length]
            except Exception:
                continue
            if len(value) == length and value not in reads:
                reads.append(value)
    return reads


def add_wide_candidate(candidates, value, length):
    """收集候选，只校验长度，不做大小写还原。

    add_candidate() 硬校验 len == 4，这里不复用它，理由见本节顶部注释。
    """
    value = clean_text(value)[:length]
    if len(value) == length and value not in candidates:
        candidates.append(value)


# 实测这个站点的字符集只有大写字母和数字（20 张人工标注样本无一例外）。把候选
# 限制到这个集合是逐位识别能到 97% 的前提：ddddocr common 模型自带 8210 个字符、
# 含大量汉字，不限制时连单字符都常被判成汉字（cap_04 整行裸读输出「叶出叫」）。
WIDE_CHARSET = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")

# 单字符切片的预处理。放大再二值化是这条路的关键：本站干扰线是细灰线，阈值一压
# 就没了，同时笔画变实、更贴近 ddddocr 的训练分布。
# 实测每位 top1：原样贴 64x64 白底 78% → 放大 3 倍 83% → 放大后二值化 97%。
# scale 3/4 配阈值 170/200/Otsu 都落在 95~97% 的平台上，不是卡在临界点上的巧合。
WIDE_CROP_SCALE = 3
WIDE_CROP_PAD = 12
WIDE_CROP_THRESHOLD = 170

# 固定阈值和 Otsu 各跑一遍。二值化必然丢信息，但两种阈值丢的不是同一批像素，
# 融合起来相当于两个半独立的读者：单用固定阈值整串 17/20，两者融合 20/20。
WIDE_THRESHOLDS = (WIDE_CROP_THRESHOLD, None)

# 集束搜索参数。宽度 24 / 每位取前 6，实测 20 张真值集 top1=20、前三=20。
WIDE_BEAM_WIDTH = 24
WIDE_POSITION_TOPK = 6

# 模型字符集到受限字符集的下标映射，按引擎缓存：字符集有 8210 项，每次请求要用
# 20 次（5 位 x 2 阈值 x 2 引擎），每次都重算纯属浪费。
_WIDE_CHARSET_INDEX = {}


def otsu_threshold(gray):
    """Otsu 类间方差最大化阈值。只在 256 级直方图上算，约 0.1ms。"""
    histogram = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    weights = np.cumsum(histogram)
    moments = np.cumsum(histogram * np.arange(256))
    total_weight = weights[-1]
    total_moment = moments[-1]
    best_variance = -1.0
    threshold = 128
    for level in range(1, 255):
        low = weights[level]
        high = total_weight - low
        if low <= 0 or high <= 0:
            continue
        gap = (moments[level] / low) - ((total_moment - moments[level]) / high)
        variance = low * high * gap * gap
        if variance > best_variance:
            best_variance = variance
            threshold = level
    return threshold


def wide_char_image(image, box, threshold):
    """把一个字符框放大、二值化、加白边，返回 PNG 字节。

    threshold 为 None 时用 Otsu 现算。白边是必要的：不留边时字符贴着图像边缘，
    识别器会当成被裁掉的笔画，实测明显掉准确率。
    """
    crop = image.crop(box).convert("L")
    scaled = crop.resize(
        (max(1, crop.width * WIDE_CROP_SCALE), max(1, crop.height * WIDE_CROP_SCALE)),
        Image.LANCZOS,
    )
    array = np.array(scaled)
    level = otsu_threshold(array) if threshold is None else threshold
    binary = Image.fromarray(np.where(array < level, 0, 255).astype(np.uint8)).convert("RGB")
    padded = Image.new(
        "RGB",
        (binary.width + 2 * WIDE_CROP_PAD, binary.height + 2 * WIDE_CROP_PAD),
        "white",
    )
    padded.paste(binary, (WIDE_CROP_PAD, WIDE_CROP_PAD))
    buffer = io.BytesIO()
    padded.save(buffer, format="PNG")
    return buffer.getvalue()


def wide_charset_index(engine, charset):
    """受限字符集在模型字符集里的下标，以及对应的大写标签。"""
    # get_charset() 每次返回新列表，所以只能拿 (引擎, 字符集长度) 当 key。缓存值里
    # 一并存下 engine 本身：不持有强引用的话，引擎被回收后 id() 可能被别的对象复用,
    # 缓存就会串味。生产里引擎是模块级单例本不会被回收，但这个坑不值得留着。
    key = (id(engine), len(charset))
    cached = _WIDE_CHARSET_INDEX.get(key)
    if cached is not None:
        return cached[1], cached[2]
    indices = []
    labels = []
    for index, char in enumerate(charset):
        if len(char) == 1 and char.upper() in WIDE_CHARSET:
            indices.append(index)
            labels.append(char.upper())
    cached = (engine, np.array(indices, dtype=np.int64), labels)
    _WIDE_CHARSET_INDEX[key] = cached
    return cached[1], cached[2]


def normalize_scores(table):
    """把一张分数表归一化成概率分布；全零时返回空表，交给调用方走兜底。"""
    total = sum(table.values())
    if total <= 0:
        return {}
    return {key: value / total for key, value in table.items()}


def wide_char_scores(engine, result):
    """单字符图的受限概率分布：大写字符 -> 归一化分数。

    单字符图上时间步没有语义（CTC 会把同一个字符摊到多帧，还可能被 blank 抢位），
    所以取每个字符在所有时间步上的最大概率，而不是走 CTC 解码。实测对整行做受限
    CTC 解码会丢字符（重复字母被折叠、blank 胜出），20 张里没有一张读全。
    大小写按 max 合并成同一个标签：本站没有小写，模型吐的小写只是同形字。
    """
    charset = result.get("charset") or []
    matrix = np.asarray(result.get("probabilities"), dtype=np.float32)
    if matrix.ndim == 3:
        matrix = matrix[:, 0, :] if matrix.shape[1] == 1 else matrix[0]
    if matrix.ndim != 2 or matrix.shape[1] != len(charset):
        return {}
    indices, labels = wide_charset_index(engine, charset)
    if indices.size == 0:
        return {}
    peaks = matrix[:, indices].max(axis=0)
    scores = {}
    for label, value in zip(labels, peaks):
        value = float(value)
        if value > scores.get(label, 0.0):
            scores[label] = value
    return normalize_scores(scores)


def wide_position_scores(image, boxes):
    """逐位概率表。返回 (融合表, 每个引擎各自的表)。

    每个字符框跑 2 个阈值 x 2 个引擎共 4 次推理，全部丢给 POOL 并发：5 位共 20 次
    推理，实测串行 144ms、并行 120ms（同一次运行内对比才有意义，见 AGENTS.md）。
    """
    engines = (OCR, OCR_BETA)
    jobs = []
    for position, box in enumerate(boxes):
        for threshold in WIDE_THRESHOLDS:
            blob = wide_char_image(image, box, threshold)
            for engine_index, engine in enumerate(engines):
                jobs.append(
                    (position, engine_index, POOL.submit(engine.classification, blob, False, True))
                )

    fused = [{} for _ in boxes]
    per_engine = [[{} for _ in boxes] for _ in engines]
    for position, engine_index, future in jobs:
        for char, value in wide_char_scores(engines[engine_index], future.result()).items():
            fused[position][char] = fused[position].get(char, 0.0) + value
            table = per_engine[engine_index][position]
            table[char] = table.get(char, 0.0) + value
    return (
        [normalize_scores(table) for table in fused],
        [[normalize_scores(table) for table in tables] for tables in per_engine],
    )


def wide_beam_candidates(tables, limit):
    """在逐位概率上做集束搜索，按整串概率降序返回候选。

    这一步取代了原来「主读数 + 手工易混对表」的做法。易混对表是照着失败样本一条条
    加的，本质是在 20 张图上拟合；集束搜索的顺序只来自每张图自己的概率，既不用维护
    表，也不会把某一张图的偶然错误固化成全局规则。
    """
    beams = [("", 0.0)]
    for table in tables:
        ranked = sorted(table.items(), key=lambda item: -item[1])[:WIDE_POSITION_TOPK]
        if not ranked:
            return []
        expanded = []
        for prefix, score in beams:
            for char, probability in ranked:
                expanded.append((prefix + char, score + math.log(probability + 1e-6)))
        expanded.sort(key=lambda item: -item[1])
        beams = expanded[:WIDE_BEAM_WIDTH]
    return [value for value, _score in beams[:limit]]


def wide_line_from_tables(tables):
    """逐位取 argmax 拼成一串，用于响应里的 default / beta 字段。"""
    chars = []
    for table in tables:
        if not table:
            return ""
        chars.append(max(table.items(), key=lambda item: item[1])[0])
    return "".join(chars)


def choose_code_wide(image_bytes, length):
    """任意长度验证码的识别路径（简直了签到弹窗是 5 字符）。

    主路径是「切分 -> 逐位放大二值化 -> 受限字符集分类 -> 集束搜索」。为什么不用
    整行读数当主力，见 choose_code_wide_line 的说明与 .local/jianzhile/ 的评测脚本：
    整行路径整串 top1 只有 13/20，这条 20/20，而且更快（120ms vs 247ms）。

    整行读数完全没参与排序，这是有意的：实测把它当额外投票掺进逐位概率，top1 会从
    20/20 掉到 18~19/20——它读错的位往往读得很自信，加权只会污染排序。它只在
    split_boxes() 切不出目标位数时作为兜底，整条替换。
    """
    try:
        flat_image, _flat_bytes = flatten_on_white(image_bytes)
        boxes = split_boxes(flat_image, length)
        if len(boxes) == length:
            fused, per_engine = wide_position_scores(flat_image, boxes)
            candidates = wide_beam_candidates(fused, MAX_WIDE_CANDIDATES)
            if candidates:
                return (
                    candidates[0],
                    candidates,
                    wide_line_from_tables(per_engine[0]),
                    wide_line_from_tables(per_engine[1]),
                )
    except Exception as exc:
        # 兜底路径不依赖切分，所以这里不能让异常冒出去把整个请求废掉。
        print(f"逐位识别失败，回退整行路径: {exc!r}", file=sys.stderr, flush=True)
    return choose_code_wide_line(image_bytes, length)


def choose_code_wide_line(image_bytes, length):
    """整行读数 + 易混对的兜底路径，只在 split_boxes() 切不出目标位数时用。

    曾是 5 字符路径的主实现，实测整串 top1 只有 13/20（换成逐位切片后是
    20/20），所以降级成兜底。留着它是因为它不依赖切分：字符一旦粘连或图上
    多出大块墨迹，split_boxes() 会返回空，那时整行读数是唯一还能出结果的。

    以下是它自己的说明：

    实测 6 张真图 ddddocr 裸输出命中 5 张，唯一的错是第 4 位 6 被读成 G,
    正是同形字符混淆。所以这里只做两件事：取多引擎整行读数，再按同形
    字符对生成少量候选。

    候选顺序直接决定成功率（脚本每张图只试前几个），排序：
      1. 主引擎读数
      2. 两引擎不一致的位 —— 独立引擎的分歧位最可能是错处
      3. 同形字符对的单字替换
    """
    # 两种预处理都要跑，因为实测各有胜负：
    #   cap_16 白底合成才读得出 GKYCD，丢弃 alpha 一个字都读不出
    #   cap_17 反过来，只有丢弃 alpha 那条路的 RapidOCR 能读出 J7MVL
    # load_image() 的 convert("RGB") 是丢弃 alpha 而非合成，两者对半透明像素
    # 的结果不同，谁也不能替代谁。
    flat_image, flat_bytes = flatten_on_white(image_bytes)
    drop_image = load_image(image_bytes)

    future_default = POOL.submit(OCR.classification, flat_bytes)
    future_beta = POOL.submit(OCR_BETA.classification, flat_bytes)
    future_drop = POOL.submit(OCR.classification, image_bytes)
    flat_rapid, _flat_crops = rapid_pass(flat_image, length)
    drop_rapid, _drop_crops = rapid_pass(drop_image, length)
    # 不走 signal_text()：它把 0→O、9→g 是为大小写对齐服务的,
    # 这个站点数字是真数字，映射掉就等于主动读错。
    default = clean_text(future_default.result())[:length]
    beta = clean_text(future_beta.result())[:length]
    drop_default = clean_text(future_drop.result())[:length]

    # ddddocr 在这个站点常凑不出目标长度（实测 cap_02: default='2gj'、beta='2jgp'）,
    # 5 位读数往往只有 RapidOCR 整行读给得出。primary 必须从所有长度合格的来源
    # 里选，否则下面的分歧位/易混对扩展一次都执行不到，候选表只剩一个孤零零的读数。
    #
    # 顺序即优先级：白底合成的两个引擎读数在前，其整行读数次之，丢弃 alpha 的
    # 补在最后——它只是为了救 cap_17 这类白底合成读不到的图。
    sources = []
    ordered = (default, beta, *flat_rapid, drop_default, *drop_rapid)
    for value in ordered:
        value = clean_text(value)[:length]
        # 严格去重：两条预处理路径常给出相同读数，合并后若不再去重，
        # 候选表里会出现同值多次，白白吃掉调用方「只试前几个」的配额。
        if len(value) == length and value not in sources:
            sources.append(value)

    # 只有在没有任何来源凑够长度时才加对比度兜底：它要多跑几次推理，但此时候选
    # 本来就是空的，没有可失去的东西。实测 cap_08 靠 1.8 档才拿到 5 位读数。
    if not sources:
        for value in wide_contrast_reads(flat_image, length):
            if value not in sources:
                sources.append(value)
    if not sources:
        for value in wide_contrast_reads(drop_image, length):
            if value not in sources:
                sources.append(value)

    candidates = []
    primary = sources[0] if sources else ""
    # 已人工核对的 3 张真图(cap_01/02/03)全是大写字母+数字，而引擎常吐小写。
    # 站点若区分大小写，全大写形式命中率更高；若不区分，这一步无害。
    if primary:
        add_wide_candidate(candidates, primary.upper(), length)
    for value in sources:
        add_wide_candidate(candidates, value, length)

    if primary:
        # 独立引擎之间的分歧位最可能是错处，优先换这些位。
        for other in sources[1:]:
            for index in range(length):
                if primary[index] != other[index]:
                    variant = primary[:index] + other[index] + primary[index + 1:]
                    add_wide_candidate(candidates, variant.upper(), length)
        for index in range(length):
            for replacement in WIDE_CONFUSIONS.get(primary[index].upper(), ()):
                variant = primary[:index] + replacement + primary[index + 1:]
                add_wide_candidate(candidates, variant.upper(), length)
            if len(candidates) >= MAX_WIDE_CANDIDATES:
                break

    # 已标注的 20 张真值全是大写字母+数字，没有一张含小写，所以含小写的候选
    # 几乎不可能是答案。把它们排到末尾（不删除：站点是否区分大小写尚未验证,
    # 万一答案真是小写，删掉就永远命中不了）。实测这一步把 cap_13 的真值从
    # 第 4 位提到第 3 位，正好进入调用方「只试前 3 个」的射程。
    candidates.sort(key=lambda value: any(ch.islower() for ch in value))

    del candidates[MAX_WIDE_CANDIDATES:]
    # 候选为空就返回空串，绝不回退到 default——那是个长度不符的读数（实测 cap_08
    # 的 'tLHZ' 只有 4 位），返回它只会让调用方提交一个必然失败的答案。
    chosen = candidates[0] if candidates else ""
    return chosen, candidates, default, beta


def decode_length_value(value):
    """length 缺省为 4，保持腾讯邮箱调用方一字不改就能继续用。"""
    if value is None:
        return LENGTH_DEFAULT
    if isinstance(value, bool) or not isinstance(value, int):
        raise RequestError(400, "length 必须是整数")
    if not LENGTH_MIN <= value <= LENGTH_MAX:
        raise RequestError(400, "length 必须在 %d~%d 之间" % (LENGTH_MIN, LENGTH_MAX))
    return value


def parse_content_length(value):
    if value is None:
        raise RequestError(400, "缺少 Content-Length", close_connection=True)
    try:
        length = int(value)
    except (TypeError, ValueError) as exc:
        raise RequestError(400, "Content-Length 无效", close_connection=True) from exc
    if length < 1:
        raise RequestError(400, "请求体不能为空", close_connection=True)
    if length > MAX_REQUEST_BYTES:
        raise RequestError(413, f"请求体不能超过 {MAX_REQUEST_BYTES} 字节", close_connection=True)
    return length


def decode_image_value(value):
    if not isinstance(value, str):
        raise RequestError(400, "image 必须是 base64 字符串")
    encoded = value.strip()
    if not encoded:
        raise RequestError(400, "image 不能为空")
    if encoded[:5].lower() == "data:":
        header, separator, encoded = encoded.partition(",")
        if not separator or ";base64" not in header.lower():
            raise RequestError(400, "image data URL 必须使用 base64 编码")
    # base64 常被换行格式化；只剔除空白，其他非法字符仍由 validate=True 拒绝。
    encoded = "".join(encoded.split())
    if not encoded:
        raise RequestError(400, "image 不能为空")
    try:
        ascii_bytes = encoded.encode("ascii")
        image_bytes = base64.b64decode(ascii_bytes, validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise RequestError(400, "image 不是有效的 base64") from exc
    if not image_bytes:
        raise RequestError(400, "image 解码结果为空")
    return image_bytes


def parse_ocr_payload(body):
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RequestError(400, "请求体不是有效的 UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise RequestError(400, "请求体必须是 JSON 对象")
    if "image" not in payload:
        raise RequestError(400, "缺少 image 字段")
    return decode_image_value(payload["image"]), decode_length_value(payload.get("length"))


class Handler(BaseHTTPRequestHandler):
    # Keep-alive: the userscript issues a fresh POST per captcha refresh, and on
    # Windows a new TCP connection per request adds avoidable latency.
    protocol_version = "HTTP/1.1"

    def _path(self):
        try:
            return urlsplit(self.path).path
        except ValueError:
            return self.path

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return True
        except CLIENT_DISCONNECT_ERRORS:
            # 浏览器切换验证码或关闭页面时可能主动断开，不应打印服务端异常栈。
            self.close_connection = True
            return False

    def _send_not_found(self):
        # POST 的未读请求体不能留给 keep-alive 连接的下一个请求解析。
        self.close_connection = True
        self._send_json(404, {"ok": False, "error": "接口不存在"})

    def do_OPTIONS(self):
        if self._path() != OCR_PATH:
            self._send_not_found()
            return
        self._send_json(200, {"ok": True})

    def do_GET(self):
        if self._path() != HEALTH_PATH:
            self._send_not_found()
            return
        self._send_json(200, {"ok": True, "service": "exmail-captcha-ocr"})

    def do_POST(self):
        if self._path() != OCR_PATH:
            self._send_not_found()
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1:
                raise RequestError(400, "必须提供一个 Content-Length", close_connection=True)
            length = parse_content_length(lengths[0])
            body = self.rfile.read(length)
            if len(body) != length:
                raise RequestError(400, "请求体不完整", close_connection=True)
            image_bytes, length = parse_ocr_payload(body)
            # length == 4 必须走原路径，逐字不变：那条路的阈值是拿标注样本
            # 拟合的，任何改动都要重跑 .local/ 下的回归脚本才算数。
            if length == LENGTH_DEFAULT:
                text, candidates, default, beta = choose_code(image_bytes)
            else:
                text, candidates, default, beta = choose_code_wide(image_bytes, length)
            self._send_json(
                200,
                {
                    "ok": True,
                    "text": text,
                    "candidates": candidates,
                    "default": default,
                    "beta": beta,
                    "length": length,
                },
            )
        except CLIENT_DISCONNECT_ERRORS:
            self.close_connection = True
        except RequestError as exc:
            if exc.close_connection:
                self.close_connection = True
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except InvalidImageError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print(f"OCR 请求处理失败: {exc!r}", file=sys.stderr, flush=True)
            self._send_json(500, {"ok": False, "error": "OCR 识别失败"})

    def log_message(self, _format, *args):
        return


class OcrHttpServer(ThreadingHTTPServer):
    """本机 OCR HTTP 服务，禁止 Windows 上多个进程静默复用同一端口。"""

    allow_reuse_address = False
    allow_reuse_port = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], CLIENT_DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


def warmup():
    """Run one throwaway request through every model.

    ONNX Runtime defers a lot of allocation and kernel selection to the first
    Run() call, so without this the first real captcha of the session pays a
    one-off penalty of a few hundred ms - exactly when the user is waiting.

    The synthetic image must contain ink in one separate column per character: on
    a blank image split_boxes() finds nothing and rapid_pass() returns early,
    leaving the recognition session cold, which is the expensive one.
    """
    # 两条路都要预热。5 字符路径共用同一批 session，但走 probability=True 的输出
    # 分支（多一次 (T, 8210) softmax），且首次调用要扫 8210 个字符建下标缓存。
    # 预热失败一律中止启动：健康检查通过而识别必然失败，是最难排查的一种坏法。
    choose_code(warmup_image(4))
    choose_code_wide(warmup_image(5), 5)


def warmup_image(count):
    """count 列独立墨迹的合成图，尺寸按真实验证码取（4 位 130x53、5 位 160x58）。"""
    width, height = (130, 53) if count == 4 else (160, 58)
    canvas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(canvas)
    step = width // (count + 1)
    for index in range(count):
        x = step // 2 + index * step
        draw.ellipse((x, 12, x + step - 8, height - 13), outline=(0, 0, 160), width=3)
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


def main():
    warmup()
    with OcrHttpServer((HOST, PORT), Handler) as server:
        print(f"exmail captcha OCR server listening on http://{HOST}:{PORT}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
