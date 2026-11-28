import base64
import http.client
import io
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ocr"))

import exmail_captcha_ocr_server as server  # noqa: E402


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (16, 8), "white").save(buffer, format="PNG")
    return buffer.getvalue()


class TextAndImageHelperTests(unittest.TestCase):
    def test_clean_text_only_keeps_ascii_alphanumeric(self):
        self.assertEqual(server.clean_text(" A\u4e2db-1\u04bb_Z "), "Ab1Z")

    def test_split_boxes_rejects_invalid_count_and_blank_image(self):
        image = Image.new("RGB", (20, 10), "white")
        self.assertEqual(server.split_boxes(image, 0), [])
        self.assertEqual(server.split_boxes(image, 1.5), [])
        self.assertEqual(server.split_boxes(image, 4), [])

    def test_load_image_decodes_valid_png(self):
        image = server.load_image(png_bytes())
        self.assertEqual(image.mode, "RGB")
        self.assertEqual(image.size, (16, 8))

    def test_load_image_marks_invalid_data(self):
        with self.assertRaises(server.InvalidImageError):
            server.load_image(b"not-an-image")


class RequestParsingTests(unittest.TestCase):
    def test_parse_content_length(self):
        self.assertEqual(server.parse_content_length("12"), 12)
        with self.assertRaisesRegex(server.RequestError, "\u7f3a\u5c11"):
            server.parse_content_length(None)
        with self.assertRaisesRegex(server.RequestError, "\u65e0\u6548"):
            server.parse_content_length("abc")
        with self.assertRaisesRegex(server.RequestError, "\u4e0d\u80fd\u4e3a\u7a7a"):
            server.parse_content_length("0")
        with self.assertRaises(server.RequestError) as context:
            server.parse_content_length(str(server.MAX_REQUEST_BYTES + 1))
        self.assertEqual(context.exception.status, 413)
        self.assertTrue(context.exception.close_connection)

    def test_parse_raw_base64(self):
        original = b"fixture-image"
        payload = json.dumps({"image": base64.b64encode(original).decode("ascii")}).encode("utf-8")
        # 不带 length 时必须默认 4，否则腾讯邮箱那条老调用方会被悄悄改道。
        self.assertEqual(server.parse_ocr_payload(payload), (original, 4))

    def test_parse_data_url_and_formatted_base64(self):
        original = b"fixture-image"
        encoded = base64.b64encode(original).decode("ascii")
        formatted = f"data:image/png;base64,{encoded[:4]}\n{encoded[4:]}"
        payload = json.dumps({"image": formatted}).encode("utf-8")
        self.assertEqual(server.parse_ocr_payload(payload), (original, 4))

    def test_rejects_invalid_json_shape_and_image(self):
        invalid_payloads = [
            b"{",
            json.dumps([]).encode("utf-8"),
            json.dumps({}).encode("utf-8"),
            json.dumps({"image": 123}).encode("utf-8"),
            json.dumps({"image": ""}).encode("utf-8"),
            json.dumps({"image": "%%%%"}).encode("utf-8"),
            json.dumps({"image": "data:image/png,AAAA"}).encode("utf-8"),
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(server.RequestError) as context:
                server.parse_ocr_payload(payload)
            self.assertEqual(context.exception.status, 400)


class HttpServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.OcrHttpServer((server.HOST, 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, name="test-ocr-http", daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.thread.join(timeout=5)
        cls.httpd.server_close()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(server.HOST, self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            payload = json.loads(raw.decode("utf-8"))
            return response.status, dict(response.getheaders()), payload
        finally:
            connection.close()

    def test_health_check_and_query_string(self):
        for path in ("/", "/?probe=1"):
            with self.subTest(path=path):
                status, headers, payload = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(payload, {"ok": True, "service": "exmail-captcha-ocr"})
                self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_unknown_paths_return_404(self):
        for method in ("GET", "POST", "OPTIONS"):
            with self.subTest(method=method):
                status, headers, payload = self.request(method, "/missing")
                self.assertEqual(status, 404)
                self.assertFalse(payload["ok"])
                self.assertEqual(headers["Connection"], "close")

    def test_options_exposes_cors_methods(self):
        status, headers, payload = self.request("OPTIONS", "/ocr")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(headers["Access-Control-Allow-Methods"], "GET, POST, OPTIONS")
        self.assertEqual(headers["Access-Control-Allow-Headers"], "Content-Type")

    def test_post_accepts_raw_base64_and_data_url(self):
        image_bytes = b"fixture-image"
        encoded = base64.b64encode(image_bytes).decode("ascii")
        responses = (encoded, f"data:image/png;base64,{encoded}")
        expected = ("Ab1Z", ["Ab1Z", "aB1z"], "ab1z", "AB1Z")
        for image_value in responses:
            with self.subTest(image_value=image_value[:10]), mock.patch.object(
                server, "choose_code", return_value=expected
            ) as choose_code:
                body = json.dumps({"image": image_value}).encode("utf-8")
                status, _, payload = self.request(
                    "POST", "/ocr?source=test", body, {"Content-Type": "application/json"}
                )
                self.assertEqual(status, 200)
                self.assertEqual(payload["text"], "Ab1Z")
                self.assertEqual(payload["candidates"], ["Ab1Z", "aB1z"])
                choose_code.assert_called_once_with(image_bytes)

    def test_post_routes_by_requested_length(self):
        # length 决定走哪条路：4 必须仍走原腾讯邮箱路径（那条路的阈值是拿标注样本
        # 拟合的），其他长度走 choose_code_wide，且 length 要回显给调用方。
        image_bytes = b"fixture-image"
        encoded = base64.b64encode(image_bytes).decode("ascii")
        wide = ("AB123", ["AB123", "AB128"], "AB123", "A8123")
        narrow = ("Ab1Z", ["Ab1Z"], "ab1z", "AB1Z")
        cases = ((5, "choose_code_wide", wide, True), (4, "choose_code", narrow, False))
        for length, target, expected, pass_length in cases:
            with self.subTest(length=length), mock.patch.object(
                server, target, return_value=expected
            ) as recogniser:
                body = json.dumps({"image": encoded, "length": length}).encode("utf-8")
                status, _, payload = self.request(
                    "POST", "/ocr", body, {"Content-Type": "application/json"}
                )
                self.assertEqual(status, 200)
                self.assertEqual(payload["text"], expected[0])
                self.assertEqual(payload["candidates"], expected[1])
                self.assertEqual(payload["length"], length)
                if pass_length:
                    recogniser.assert_called_once_with(image_bytes, length)
                else:
                    recogniser.assert_called_once_with(image_bytes)

    def test_post_rejects_unsupported_length(self):
        encoded = base64.b64encode(b"fixture-image").decode("ascii")
        for length in (0, server.LENGTH_MAX + 1, "5", True):
            with self.subTest(length=length):
                body = json.dumps({"image": encoded, "length": length}).encode("utf-8")
                status, _, payload = self.request(
                    "POST", "/ocr", body, {"Content-Type": "application/json"}
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])
                self.assertIn("length", payload["error"])

    def test_post_client_errors_return_400(self):
        cases = (
            b"{",
            json.dumps([]).encode("utf-8"),
            json.dumps({}).encode("utf-8"),
            json.dumps({"image": "%%%%"}).encode("utf-8"),
        )
        for body in cases:
            with self.subTest(body=body):
                status, _, payload = self.request("POST", "/ocr", body, {"Content-Type": "application/json"})
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])

    def test_post_rejects_invalid_image_with_400(self):
        image_value = base64.b64encode(b"not-an-image").decode("ascii")
        body = json.dumps({"image": image_value}).encode("utf-8")
        status, _, payload = self.request("POST", "/ocr", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertIn("\u56fe\u7247", payload["error"])

    def test_post_limits_request_size_with_413(self):
        connection = http.client.HTTPConnection(server.HOST, self.port, timeout=5)
        try:
            connection.putrequest("POST", "/ocr")
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(server.MAX_REQUEST_BYTES + 1))
            connection.endheaders()
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 413)
            self.assertFalse(payload["ok"])
            self.assertEqual(response.getheader("Connection"), "close")
        finally:
            connection.close()

    def test_internal_ocr_error_returns_500(self):
        encoded = base64.b64encode(b"fixture-image").decode("ascii")
        body = json.dumps({"image": encoded}).encode("utf-8")
        captured = io.StringIO()
        with mock.patch.object(server, "choose_code", side_effect=RuntimeError("inference failed")), mock.patch.object(
            server.sys, "stderr", captured
        ):
            status, _, payload = self.request("POST", "/ocr", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 500)
        self.assertEqual(payload, {"ok": False, "error": "OCR \u8bc6\u522b\u5931\u8d25"})
        self.assertIn("inference failed", captured.getvalue())


class LifecycleTests(unittest.TestCase):
    def test_warmup_propagates_model_failure(self):
        with mock.patch.object(server, "choose_code", side_effect=RuntimeError("warmup failed")):
            with self.assertRaisesRegex(RuntimeError, "warmup failed"):
                server.warmup()

    def test_second_server_cannot_bind_same_port(self):
        first = server.OcrHttpServer((server.HOST, 0), server.Handler)
        port = first.server_address[1]
        second = None
        try:
            with self.assertRaises(OSError):
                second = server.OcrHttpServer((server.HOST, port), server.Handler)
        finally:
            if second is not None:
                second.server_close()
            first.server_close()

    def test_port_can_be_rebound_after_close(self):
        first = server.OcrHttpServer((server.HOST, 0), server.Handler)
        port = first.server_address[1]
        first.server_close()
        replacement = server.OcrHttpServer((server.HOST, port), server.Handler)
        replacement.server_close()

    def test_port_can_be_rebound_after_serving_request(self):
        first = server.OcrHttpServer((server.HOST, 0), server.Handler)
        port = first.server_address[1]
        thread = threading.Thread(target=first.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection(server.HOST, port, timeout=5)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        finally:
            connection.close()
            first.shutdown()
            thread.join(timeout=5)
            first.server_close()
        replacement = server.OcrHttpServer((server.HOST, port), server.Handler)
        replacement.server_close()




def captcha_like_png(count=5, width=160, height=58):
    """画 count 个分离的深色字符样墨迹，供切分与不变量测试使用。

    不用 .local/ 里的真实样本：那个目录不入库，测试必须在只 clone 仓库的机器上
    也能跑。这里只断言不变量（长度、去重、字符集、首选=第一个候选），不断言认成
    什么——识别正确率需要另用人工标注和独立留出集评测。
    """
    canvas = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)
    step = width // (count + 1)
    for index in range(count):
        x = step // 2 + index * step
        draw.rectangle((x, 12, x + 3, 44), fill=(20, 20, 40, 255))
        draw.rectangle((x + 12, 12, x + 15, 44), fill=(20, 20, 40, 255))
        draw.rectangle((x, 26, x + 15, 29), fill=(20, 20, 40, 255))
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


class LengthDecodingTests(unittest.TestCase):
    def test_length_defaults_to_four(self):
        self.assertEqual(server.decode_length_value(None), server.LENGTH_DEFAULT)

    def test_length_accepts_supported_range(self):
        for value in range(server.LENGTH_MIN, server.LENGTH_MAX + 1):
            with self.subTest(value=value):
                self.assertEqual(server.decode_length_value(value), value)

    def test_length_rejects_non_integers_and_out_of_range(self):
        # bool 是 int 的子类，必须单独挡掉，否则 {"length": true} 会被当成 1。
        for value in (True, False, "5", 5.0, 0, server.LENGTH_MAX + 1, -1):
            with self.subTest(value=value):
                with self.assertRaises(server.RequestError):
                    server.decode_length_value(value)

    def test_payload_carries_requested_length(self):
        encoded = base64.b64encode(b"fixture-image").decode("ascii")
        payload = json.dumps({"image": encoded, "length": 5}).encode("utf-8")
        self.assertEqual(server.parse_ocr_payload(payload), (b"fixture-image", 5))


class WideHelperTests(unittest.TestCase):
    def test_otsu_threshold_separates_two_peaks(self):
        array = np.array([[0] * 8 + [255] * 8], dtype=np.uint8)
        threshold = server.otsu_threshold(array)
        self.assertTrue(0 < threshold < 255)
        self.assertTrue((array < threshold).sum() == 8)

    def test_wide_char_image_is_binary_with_white_border(self):
        image = Image.new("RGB", (20, 20), "white")
        image.paste((0, 0, 0), (5, 5, 15, 15))
        blob = server.wide_char_image(image, (0, 0, 20, 20), server.WIDE_CROP_THRESHOLD)
        with Image.open(io.BytesIO(blob)) as decoded:
            array = np.array(decoded.convert("L"))
        self.assertEqual(
            array.shape,
            (20 * server.WIDE_CROP_SCALE + 2 * server.WIDE_CROP_PAD,
             20 * server.WIDE_CROP_SCALE + 2 * server.WIDE_CROP_PAD),
        )
        self.assertEqual(set(np.unique(array).tolist()), {0, 255})
        # 白边必须真的是白的，否则识别器会把边缘当成笔画
        self.assertTrue((array[: server.WIDE_CROP_PAD, :] == 255).all())

    def test_wide_char_scores_restricts_charset_and_folds_case(self):
        # 伪造一份概率输出：受限字符集外的项必须被丢掉，大小写按 max 合并。
        charset = ["", "A", "a", "3", "\u4e2d", "-"]
        probabilities = [
            [[0.0, 0.10, 0.60, 0.05, 0.90, 0.90]],
            [[0.0, 0.20, 0.10, 0.30, 0.90, 0.90]],
        ]
        scores = server.wide_char_scores(
            object(), {"charset": charset, "probabilities": probabilities}
        )
        self.assertEqual(set(scores), {"A", "3"})
        # A 取 max(0.10,0.20,0.60,0.10)=0.60，3 取 max(0.05,0.30)=0.30，归一化后
        self.assertAlmostEqual(scores["A"], 0.60 / 0.90, places=6)
        self.assertAlmostEqual(scores["3"], 0.30 / 0.90, places=6)

    def test_wide_char_scores_rejects_shape_mismatch(self):
        result = {"charset": ["", "A"], "probabilities": [[[0.1, 0.2, 0.3]]]}
        self.assertEqual(server.wide_char_scores(object(), result), {})

    def test_wide_beam_candidates_orders_by_joint_probability(self):
        tables = [{"A": 0.7, "B": 0.3}, {"1": 0.6, "2": 0.4}]
        self.assertEqual(
            server.wide_beam_candidates(tables, 4), ["A1", "A2", "B1", "B2"]
        )

    def test_wide_beam_candidates_gives_up_on_empty_position(self):
        self.assertEqual(server.wide_beam_candidates([{"A": 1.0}, {}], 4), [])

    def test_wide_line_from_tables_picks_argmax(self):
        self.assertEqual(
            server.wide_line_from_tables([{"A": 0.4, "B": 0.6}, {"7": 0.9, "1": 0.1}]), "B7"
        )
        self.assertEqual(server.wide_line_from_tables([{"A": 1.0}, {}]), "")

    def test_normalize_scores_handles_empty_and_zero(self):
        self.assertEqual(server.normalize_scores({}), {})
        self.assertEqual(server.normalize_scores({"A": 0.0}), {})
        self.assertEqual(server.normalize_scores({"A": 1.0, "B": 3.0}), {"A": 0.25, "B": 0.75})


class WidePathTests(unittest.TestCase):
    def test_blank_image_falls_back_to_line_path(self):
        # 纯白图上 split_boxes() 找不到墨迹，必须整条换到整行兜底路径。
        blob = png_bytes()
        expected = ("AB123", ["AB123"], "AB123", "AB123")
        with mock.patch.object(server, "choose_code_wide_line", return_value=expected) as fallback:
            self.assertEqual(server.choose_code_wide(blob, 5), expected)
        fallback.assert_called_once_with(blob, 5)

    def test_position_failure_falls_back_to_line_path(self):
        blob = captcha_like_png(5)
        expected = ("AB123", ["AB123"], "AB123", "AB123")
        with mock.patch.object(
            server, "wide_position_scores", side_effect=RuntimeError("boom")
        ), mock.patch.object(
            server, "choose_code_wide_line", return_value=expected
        ) as fallback, mock.patch.object(server.sys, "stderr", io.StringIO()) as captured:
            self.assertEqual(server.choose_code_wide(blob, 5), expected)
        fallback.assert_called_once_with(blob, 5)
        self.assertIn("boom", captured.getvalue())

    def test_five_char_image_yields_valid_candidates(self):
        chosen, candidates, default, beta = server.choose_code_wide(captcha_like_png(5), 5)
        self.assertTrue(candidates, "五列墨迹的图必须能出候选")
        self.assertEqual(chosen, candidates[0])
        self.assertEqual(len(candidates), len(set(candidates)), "候选不能重复")
        self.assertLessEqual(len(candidates), server.MAX_WIDE_CANDIDATES)
        for value in candidates:
            self.assertEqual(len(value), 5)
            self.assertTrue(set(value) <= server.WIDE_CHARSET, value)
        for value in (default, beta):
            self.assertEqual(len(value), 5)
            self.assertTrue(set(value) <= server.WIDE_CHARSET, value)

    def test_split_boxes_honours_requested_count(self):
        image = server.load_image(captcha_like_png(5))
        self.assertEqual(len(server.split_boxes(image, 5)), 5)

if __name__ == "__main__":
    unittest.main()
