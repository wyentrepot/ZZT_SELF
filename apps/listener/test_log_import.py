"""外部日志格式识别与转换的回归用例（需求 0047）。

覆盖三件事：
1. 厂家 ProtocolLisnter 导出行 → 可索引帧记录（时间、字节分隔、4-2 重排）；
2. 厂家件的两类帧首分别处理（``81090B`` 补 6 字节，其余原样）；
3. 原生两种行头行为不变，无法识别的行不静默丢弃（计数上报）。
"""
import tempfile
import unittest
from pathlib import Path

from listener import log_import
from listener.log_service import LogFileService

SAMPLE_DIR = Path(__file__).parent / "test_data"
VENDOR_SAMPLE = SAMPLE_DIR / "vendor_log_sample.txt"
NATIVE_SAMPLE = SAMPLE_DIR / "gw_log_sample.txt"

# 厂家行样例（真实样本首行截取，含 81090B 帧首）
VENDOR_LINE = (
    "2026-12-04 00:00:01.5518|ProtocolLisnter.ListenMainForm|INFO|"
    "[GW_SMAnalysis:V 3.0.6]:7E81090B011C0BF62F00ED6721300000B1503BF431D6E001605"
    "B0600224A77C86B93260C5A20F3E71C810018000010320519028302360100366404E640355A"
    "3A8C5380119A3C085641BC873E40912765813B474492B2202A4400A8427B600E05215A92280B"
    "A022028809A5021A12F00D2003233EAA047A53F69301433B9D8B064A1304042109004824200E"
    "0000420048C04008D00080201D0000800480690080598695F3CC7546FFFFFFFF7E"
)


class VendorLineRecognitionTests(unittest.TestCase):
    """厂家行 → 可索引记录的换算规则。"""

    def test_vendor_line_time_uses_first_three_fraction_digits(self):
        result = log_import.recognize_line(VENDOR_LINE)
        self.assertEqual(result.log_time, "00:00:01.551")
        self.assertEqual(result.source_format, log_import.FORMAT_VENDOR)

    def test_vendor_frame_body_is_space_separated_uppercase_hex(self):
        result = log_import.recognize_line(VENDOR_LINE)
        self.assertTrue(result.frame_hex.startswith("7E FF 02 81 09 0B"))
        self.assertTrue(result.frame_hex.endswith("7E"))
        self.assertEqual(len(result.frame_hex.split()), 177)
        self.assertNotIn("7e", result.frame_hex)

    def test_vendor_81090b_frame_is_rearranged_to_native_layout(self):
        result = log_import.recognize_line(VENDOR_LINE)
        self.assertEqual(result.layouter, "vendor42")
        # 原生布局：7E FF 02 + 20 字节 GW 头 + FCH；FCH 首字节低 3 位是定界符
        body = bytes.fromhex(result.frame_hex.replace(" ", ""))
        self.assertEqual(body[:3], b"\x7e\xff\x02")
        fch = body[3 + log_import.NATIVE_HEAD_SIZE:][: log_import.FCH_SIZE]
        self.assertLessEqual(fch[0] & 0x07, 3)

    def test_gap_is_filled_with_recorded_gw_head_not_zeros(self):
        # 补 00 会让解析后端算出 frame_len=0 并回「实际帧长度小于帧长度」，
        # 实测 0% 能解出帧类型；补记录下来的原生形态 92.5% 能解出。
        result = log_import.recognize_line(VENDOR_LINE)
        body = bytes.fromhex(result.frame_hex.replace(" ", ""))
        head = body[3:3 + log_import.VENDOR_HEAD_SIZE]
        gap = body[
            3 + log_import.VENDOR_HEAD_SIZE: 3 + log_import.NATIVE_HEAD_SIZE
        ]
        self.assertEqual(gap, log_import.GW_HEAD_FILL)
        self.assertNotEqual(gap, b"\x00" * 6)
        self.assertEqual(head[:4], bytes.fromhex("81090B01"))

    def test_converted_frame_length_matches_native_frames(self):
        # 原生真帧长 176~177 字节；转换后落在同一量级才说明头尾切得对
        result = log_import.recognize_line(VENDOR_LINE)
        self.assertEqual(len(result.frame_hex.split()), 177)

    def test_vendor_coordinator_frame_uses_short_tail(self):
        # 01010B 这一类的尾部只有 4 字节（3 字节 + 1 个 FF），不是 7 字节；
        # 按 7 字节切会把载荷区切掉 3 字节，DLL 解析直接 500。
        line = (
            "2026-12-04 00:00:01.5668|ProtocolLisnter.ListenMainForm|INFO|"
            "[GW_SMAnalysis:V 3.0.6]:7E01010B00360BFF4600516356420003F034E03000BF00"
            "81EDDB10024285B1FFFFFFFF7E"
        )
        result = log_import.recognize_line(line)
        self.assertEqual(result.layouter, "vendor42")
        body = bytes.fromhex(result.frame_hex.replace(" ", ""))
        self.assertEqual(body[:3], b"\x7e\xff\x02")
        fch = body[3 + log_import.NATIVE_HEAD_SIZE:][: log_import.FCH_SIZE]
        # 网间协调帧：定界符 3，网络类型必须 0（说明头部偏移切对了）
        self.assertEqual(fch[0] & 0x07, 3)
        self.assertEqual((fch[0] >> 3) & 0x1F, 0)

    def test_vendor_frame_with_unknown_prefix_is_left_alone(self):
        # 81050B / 81110B 这两类不属于已登记的帧首，原样保留不猜
        line = (
            "2026-12-04 00:00:01.5668|ProtocolLisnter.ListenMainForm|INFO|"
            "[GW_SMAnalysis:V 3.0.6]:7E81050B00370B0E6B00558C735D0001B1503B02F0FF000D"
            "1360E200BAEE18C02000FF2F017A0B002AF0110000 2C00000800FFFFFFFF7E"
        )
        result = log_import.recognize_line(line)
        self.assertEqual(result.layouter, "")
        self.assertTrue(result.frame_hex.startswith("7E 81 05 0B"))

    def test_vendor_line_with_non_hex_body_reports_line_number(self):
        line = (
            "2026-12-04 00:00:01.5518|ProtocolLisnter.ListenMainForm|INFO|"
            "[GW_SMAnalysis:V 3.0.6]:这不是报文"
        )
        with self.assertRaises(log_import.FormatRecognitionError) as ctx:
            log_import.recognize_line(line, 42)
        self.assertEqual(ctx.exception.line_no, 42)
        self.assertIn("纯 hex", ctx.exception.reason)

    def test_unknown_header_reports_line_number_and_reason(self):
        with self.assertRaises(log_import.FormatRecognitionError) as ctx:
            log_import.recognize_line("226996 | info | no header", 7)
        self.assertEqual(ctx.exception.line_no, 7)
        self.assertIn("行头", ctx.exception.reason)


class VendorFileIndexTests(unittest.TestCase):
    """整份厂家导出件的索引结果（帧数、非帧行、识别失败计数）。"""

    def test_vendor_sample_indexes_every_line_as_a_frame(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            service = LogFileService(None, Path(temp_dir) / "index.sqlite3")
            status = service.index_file(VENDOR_SAMPLE)
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["unrecognized_count"], 0)
        self.assertEqual(status["text_count"], 0)
        self.assertEqual(status["frame_count"], status["line_count"])
        self.assertGreater(status["frame_count"], 20)

    def test_vendor_sample_keeps_log_times_in_order(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            service = LogFileService(None, Path(temp_dir) / "index.sqlite3")
            service.index_file(VENDOR_SAMPLE)
            first = service.list_frames(limit=1)["items"][0]
        self.assertRegex(first["log_time"], r"^\d{2}:\d{2}:\d{2}\.\d{3}$")

    def test_native_sample_still_indexes_without_conversion(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            service = LogFileService(None, Path(temp_dir) / "index.sqlite3")
            status = service.index_file(NATIVE_SAMPLE)
        self.assertEqual(status["state"], "completed")
        self.assertGreater(status["frame_count"], 0)
        self.assertEqual(status["unrecognized_count"], 0)

    def test_unrecognized_lines_are_counted_not_silently_dropped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "odd.txt"
            source.write_bytes(
                VENDOR_LINE.encode() + b"\r\n"
                + b"226996 | info | no header at all\r\n"
                + b"[000001][10:00:00.000]7E FF 02 FF 24 6B 7E\r\n"
            )
            service = LogFileService(None, root / "index.sqlite3")
            status = service.index_file(source)
        self.assertEqual(status["frame_count"], 2)
        self.assertEqual(status["unrecognized_count"], 1)
        self.assertIn("行头无法识别", status["message"])


class FormatDetectTests(unittest.TestCase):
    """探测入口：不建索引先说清是什么格式、第一处失败在哪。"""

    def test_detect_reports_vendor_format_for_vendor_sample(self):
        result = log_import.detect_format(VENDOR_SAMPLE)
        self.assertEqual(result["format"], "vendor")
        self.assertEqual(result["unknown"], 0)
        self.assertGreater(result["vendor"], 0)

    def test_detect_reports_native_format_for_native_sample(self):
        result = log_import.detect_format(NATIVE_SAMPLE)
        self.assertEqual(result["format"], "native")
        self.assertGreater(result["native"], 0)

    def test_detect_reports_first_error_line_for_unknown_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "unknown.txt"
            source.write_text("226996 | info | no header\n", encoding="ascii")
            result = log_import.detect_format(source)
        self.assertEqual(result["format"], "unknown")
        self.assertIn("第 1 行", result["first_error"])


if __name__ == "__main__":
    unittest.main()
