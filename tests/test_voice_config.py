"""Test module giọng nói: gom cấu hình + cắm giọng riêng đã fine-tune."""

import os
import sys
import tempfile
from types import ModuleType
from types import SimpleNamespace

from voice import config as vcfg
from voice import piper_voice


def _cfg(**kw):
    """Giả `utils.config.config` — chỉ có những trường được truyền vào."""
    return SimpleNamespace(**kw)


# --- gom cấu hình -------------------------------------------------------------------

def test_gom_du_ca_hai_chieu():
    vc = vcfg.from_config(_cfg(STT_ENGINE="whisper", TTS_ENGINE="gtts",
                               SAMPLE_RATE=22050, TTS_SPEED=1.5))
    assert vc.nghe.engine == "whisper"
    assert vc.nghe.sample_rate == 22050
    assert vc.noi.engine == "gtts"
    assert vc.noi.speed == 1.5


def test_gom_rieng_timeout_bat_dau_va_pre_roll():
    vc = vcfg.from_config(_cfg(
        SPEECH_START_TIMEOUT_SECONDS=20.0,
        SPEECH_PRE_ROLL_SECONDS=0.45))
    assert vc.nghe.speech_start_timeout_s == 20.0
    assert vc.nghe.pre_roll_s == 0.45


def test_thieu_truong_thi_dung_mac_dinh_chu_khong_no():
    """Tham số Piper chỉ có khi người dùng khai trong .env — trợ lý phải chạy khi chưa khai."""
    vc = vcfg.from_config(_cfg())
    assert vc.noi.engine == "gtts"
    assert vc.noi.piper_model == ""
    assert vc.dung_giong_rieng is False


def test_wake_words_tach_va_bo_khoang_trang():
    vc = vcfg.from_config(_cfg(WAKE_WORDS="trợ lý, jarvis ,, alice"))
    assert vc.wake_words == ("trợ lý", "jarvis", "alice")


def test_dung_giong_rieng_khi_engine_la_piper():
    assert vcfg.from_config(_cfg(TTS_ENGINE="piper")).dung_giong_rieng is True


def test_khong_doc_thang_bien_moi_truong():
    """`utils/config.py` VẪN là nơi duy nhất đọc env — module này chỉ nhóm lại.

    Hai nơi cùng đọc env là hai nguồn sự thật, và chúng sẽ lệch nhau.

    Soi bằng AST chứ không tìm chuỗi: chính docstring của module có nhắc `os.environ` để
    giải thích điều này, tìm chuỗi sẽ bắt nhầm đúng câu văn nói rằng nó không làm vậy.
    """
    import ast

    nguon = open(os.path.join(os.path.dirname(vcfg.__file__), "config.py"),
                 encoding="utf-8").read()
    for node in ast.walk(ast.parse(nguon)):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("environ", "getenv"), "đọc env thẳng trong voice/config.py"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            ten = getattr(node, "module", None) or ""
            assert "os" not in ten.split("."), "voice/config.py không cần tới `os`"


# --- giọng riêng: báo rõ lý do thay vì im lặng ---------------------------------------

def test_chua_khai_model_thi_noi_ro():
    thieu = piper_voice.PiperVoice(vcfg.NoiConfig()).thieu_gi()
    assert any("PIPER_MODEL" in t for t in thieu)


def test_khai_model_nhung_khong_co_file_thi_noi_ro():
    thieu = piper_voice.PiperVoice(
        vcfg.NoiConfig(piper_model="C:/khong/co/that.onnx")).thieu_gi()
    assert any("không thấy file model" in t for t in thieu)


def test_co_onnx_nhung_thieu_json_thi_noi_ro():
    """Piper xuất ra CẶP file. Thiếu .json là lỗi rất dễ mắc khi copy model sang máy khác."""
    with tempfile.TemporaryDirectory() as d:
        onnx = os.path.join(d, "giong.onnx")
        open(onnx, "wb").close()
        thieu = piper_voice.PiperVoice(vcfg.NoiConfig(piper_model=onnx)).thieu_gi()
    assert any("không thấy file cấu hình" in t for t in thieu)


def test_suy_ra_duong_dan_config_tu_model():
    v = piper_voice.PiperVoice(vcfg.NoiConfig(piper_model="a/giong.onnx"))
    assert v.config == "a/giong.onnx.json"


def test_engine_khong_phai_piper_thi_tao_tra_None():
    assert piper_voice.tao(vcfg.NoiConfig(engine="gtts")) is None


def test_piper_thieu_dieu_kien_thi_tra_None_chu_khong_nem(caplog):
    """Giọng riêng hỏng chỉ nên làm trợ lý ĐỔI GIỌNG, không được làm nó câm."""
    import logging

    with caplog.at_level(logging.WARNING):
        got = piper_voice.tao(vcfg.NoiConfig(engine="piper", piper_model="/khong/co.onnx"))
    assert got is None
    assert 'diagnostic event' in caplog.text
    assert '/khong/co.onnx' not in caplog.text


# --- bộ tổng hợp coi giọng riêng như một engine sinh file -----------------------------

def test_piper_dung_chung_duong_phat_voi_gtts():
    """`piper` cũng sinh file rồi phát, nên tái dùng hết barge-in / robot / chỉnh tốc độ.

    Kiểm qua thuộc tính `_phat_qua_file` — nó tồn tại để thêm engine sinh file chỉ phải
    sửa MỘT chỗ, thay vì 6 nhánh `engine_type == "gtts"` rải khắp file.
    """
    from voice.speech_synthesizer import SpeechSynthesizer

    tu = SpeechSynthesizer.__new__(SpeechSynthesizer)
    for e, mong_doi in (("gtts", True), ("piper", True), ("pyttsx3", False)):
        tu.engine_type = e
        assert tu._phat_qua_file is mong_doi, e


# --- giọng clone VieNeu: nạp nền, suy biến an toàn ------------------------------------

def test_vieneu_chua_khai_ref_thi_noi_ro():
    from voice import vieneu_voice
    thieu = vieneu_voice.VieneuVoice(vcfg.NoiConfig(engine="vieneu")).thieu_gi()
    assert any("VIENEU_REF_AUDIO" in t for t in thieu)


def test_vieneu_ref_khong_ton_tai_thi_noi_ro():
    from voice import vieneu_voice
    thieu = vieneu_voice.VieneuVoice(
        vcfg.NoiConfig(engine="vieneu", vieneu_ref_audio="C:/khong/co.wav")).thieu_gi()
    assert any("không thấy file audio mẫu" in t for t in thieu)


def test_engine_khac_thi_tao_tra_None():
    from voice import vieneu_voice
    assert vieneu_voice.tao(vcfg.NoiConfig(engine="gtts")) is None


def test_chua_nap_xong_thi_synth_tra_False_chu_khong_no():
    """~20s đầu model chưa sẵn sàng — đó là đường chạy BÌNH THƯỜNG, không phải lỗi."""
    from voice import vieneu_voice
    v = vieneu_voice.VieneuVoice(vcfg.NoiConfig(engine="vieneu", vieneu_ref_audio="x.wav"))
    assert v.san_sang is False
    assert v.synth_wav("bất kỳ", "khong_ghi_gi.wav") is False


def test_vieneu_bao_hoan_tat_ke_ca_khi_nap_loi(monkeypatch):
    """Startup waiter phải được đánh thức cả ở nhánh lỗi, không thể treo đến vô hạn."""
    from voice import vieneu_voice

    fake_module = ModuleType("vieneu")

    class _BrokenVieneu:
        def __init__(self, **_kwargs):
            raise RuntimeError("model broken")

    fake_module.Vieneu = _BrokenVieneu
    monkeypatch.setitem(sys.modules, "vieneu", fake_module)
    v = vieneu_voice.VieneuVoice(
        vcfg.NoiConfig(engine="vieneu", vieneu_ref_audio="x.wav"))

    v._nap()

    assert v.nap_xong is True
    assert v.doi_san_sang(timeout=0) is False


def test_speech_synth_waits_for_vieneu_but_not_other_engines():
    from voice.speech_synthesizer import SpeechSynthesizer

    class _Voice:
        def __init__(self):
            self.timeout = None

        def doi_san_sang(self, timeout=None):
            self.timeout = timeout
            return True

    voice = _Voice()
    synth = SpeechSynthesizer.__new__(SpeechSynthesizer)
    synth.engine_type = "vieneu"
    synth._giong_rieng = voice
    assert synth.wait_until_voice_ready(12) is True
    assert voice.timeout == 12

    synth._giong_rieng = None
    assert synth.wait_until_voice_ready(0) is False
    synth.engine_type = "gtts"
    assert synth.wait_until_voice_ready(0) is True


def test_dang_nap_KHONG_bi_tat_vinh_vien():
    """Bẫy thật: `_giong_rieng_synth` tắt hẳn giọng riêng sau lần hỏng đầu.

    VieNeu nạp nền nên câu ĐẦU TIÊN luôn rơi vào lúc chưa xong. Nếu coi đó là hỏng thì
    giọng riêng không bao giờ được dùng — nạp xong cũng vô ích.
    """
    from voice.speech_synthesizer import SpeechSynthesizer

    class _DangNap:
        san_sang = False
        def synth_wav(self, text, path):
            raise AssertionError("không được gọi khi chưa sẵn sàng")

    tu = SpeechSynthesizer.__new__(SpeechSynthesizer)
    tu._giong_rieng = _DangNap()
    assert tu._giong_rieng_synth("xin chào") is None
    assert tu._giong_rieng is not None, "chưa nạp xong KHÔNG phải lý do để tắt vĩnh viễn"


def test_hong_THAT_thi_tat_vinh_vien():
    """Ngược lại: hỏng thật thì thôi, khỏi thử lại mỗi câu."""
    from voice.speech_synthesizer import SpeechSynthesizer

    class _Hong:
        san_sang = True
        def synth_wav(self, text, path):
            return False

    tu = SpeechSynthesizer.__new__(SpeechSynthesizer)
    tu._giong_rieng = _Hong()
    assert tu._giong_rieng_synth("xin chào") is None
    assert tu._giong_rieng is None


def test_vieneu_cung_dung_duong_phat_qua_file():
    from voice.speech_synthesizer import SpeechSynthesizer
    tu = SpeechSynthesizer.__new__(SpeechSynthesizer)
    for e, mong_doi in (("gtts", True), ("piper", True), ("vieneu", True), ("pyttsx3", False)):
        tu.engine_type = e
        assert tu._phat_qua_file is mong_doi, e


# --- đường dẫn trong .env: KHÔNG được phụ thuộc thư mục chạy lệnh --------------------

def test_duong_dan_tuong_doi_quy_ve_goc_du_an(monkeypatch):
    from utils.config import _ROOT, _get_path

    monkeypatch.setenv("VIENEU_REF_AUDIO", "my_dataset_builder/ref/mau.wav")
    assert _get_path("VIENEU_REF_AUDIO") == str(_ROOT / "my_dataset_builder" / "ref" / "mau.wav")


def test_duong_dan_khong_doi_theo_thu_muc_chay_lenh(monkeypatch, tmp_path):
    """HỒI QUY: `launch_assistant.vbs` đặt cwd = `src/`, nên `VIENEU_REF_AUDIO` tương đối
    trỏ vào `src/my_dataset_builder/...` — không có file, trợ lý im lặng rơi về giọng
    Google. Mở bằng shortcut hay gõ tay từ gốc repo đều phải ra CÙNG một đường dẫn."""
    from utils.config import _get_path

    monkeypatch.setenv("PIPER_MODEL", "models/giong_rieng.onnx")
    tu_goc = _get_path("PIPER_MODEL")
    monkeypatch.chdir(tmp_path)
    assert _get_path("PIPER_MODEL") == tu_goc


def test_duong_dan_tuyet_doi_giu_nguyen(monkeypatch, tmp_path):
    from utils.config import _get_path

    tuyet_doi = str(tmp_path / "giong.wav")
    monkeypatch.setenv("VIENEU_REF_AUDIO", tuyet_doi)
    assert _get_path("VIENEU_REF_AUDIO") == tuyet_doi


def test_khong_khai_thi_van_rong(monkeypatch):
    """Rỗng phải ra rỗng, KHÔNG thành chính gốc dự án — nơi gọi dựa vào '' để dùng mặc định."""
    from utils.config import _get_path

    monkeypatch.delenv("MEMORY_PATH", raising=False)
    assert _get_path("MEMORY_PATH") == ""
    monkeypatch.setenv("MEMORY_PATH", "   ")
    assert _get_path("MEMORY_PATH") == ""


# --- streaming PCM + enroll voice 1 lần cho VieNeu ------------------------------------

def test_vieneu_enrolls_voice_once_and_streams_pcm(monkeypatch):
    import numpy as np
    from voice import vieneu_voice

    calls = []

    class _FakeVieneu:
        sample_rate = 48000

        def __init__(self, **_kwargs):
            pass

        def add_voice(self, name, ref_audio):
            calls.append(("add_voice", name, ref_audio))
            return "enrolled_" + name

        def infer(self, text, **kwargs):
            calls.append(("infer", text, kwargs))
            return np.zeros(4800, dtype=np.float32)

        def infer_stream(self, text, **kwargs):
            calls.append(("infer_stream", text, kwargs))
            yield np.array([0.5, -0.5], dtype=np.float32)
            yield np.array([0.25, -0.25], dtype=np.float32)

    fake_module = ModuleType("vieneu")
    fake_module.Vieneu = _FakeVieneu
    monkeypatch.setitem(sys.modules, "vieneu", fake_module)

    v = vieneu_voice.VieneuVoice(vcfg.NoiConfig(engine="vieneu", vieneu_ref_audio="ref.wav"))
    v._nap()
    assert v.san_sang is True

    chunks = list(v.stream_pcm("Câu một. Câu hai."))
    assert len(chunks) == 2
    assert chunks[0][1] == 48000 and chunks[0][0].dtype == np.int16
    assert calls[0] == ("add_voice", "alice_clone", "ref.wav")
    assert calls[1][2] == {"voice": "enrolled_alice_clone"}
    assert calls[2][0] == "infer_stream"
    assert calls[2][2]["voice"] == "enrolled_alice_clone"
    assert "ref_audio" not in calls[2][2]


def test_vieneu_stream_stops_on_barge_in(monkeypatch):
    import numpy as np
    from voice import vieneu_voice

    v = vieneu_voice.VieneuVoice(vcfg.NoiConfig(engine="vieneu", vieneu_ref_audio="ref.wav"))
    v._voice_name = "alice_clone"

    class _StreamTTS:
        sample_rate = 48000

        def infer_stream(self, text, **kwargs):
            yield np.ones(10, dtype=np.float32)
            yield np.ones(10, dtype=np.float32)
            yield np.ones(10, dtype=np.float32)

    v._tts = _StreamTTS()
    seen = []
    for pcm, sr in v.stream_pcm("Một. Hai. Ba.", should_stop=lambda: len(seen) >= 1):
        seen.append((pcm, sr))
    assert len(seen) == 1


def test_speech_synth_streams_full_text_without_splitting_sentences(monkeypatch):
    import numpy as np
    from voice import speech_synthesizer as ss

    synth = ss.SpeechSynthesizer.__new__(ss.SpeechSynthesizer)
    synth.engine_type = "vieneu"
    synth._speak_gen = 0
    synth.robot = False
    synth.speed = 1.0
    synth.volume = 0.8
    synth._stream_channel = None

    captured_texts = []
    played = []

    class _StreamVoice:
        san_sang = True

        def stream_pcm(self, text, should_stop=None):
            captured_texts.append(text)
            # 2 chunks (100ms + 100ms @ 48kHz) -> kiểm tra gom lead buffer >=160ms rồi queue()
            yield np.ones(4800, dtype=np.int16), 48000
            yield np.ones(4800, dtype=np.int16), 48000
            yield np.ones(4800, dtype=np.int16), 48000

    class _FakeChannel:
        def __init__(self):
            self._queued = None
            self._busy = False

        def set_volume(self, v):
            played.append(("vol", v))

        def play(self, sound):
            played.append(("play", len(sound)))
            self._busy = True

        def queue(self, sound):
            played.append(("queue", len(sound)))
            self._busy = False  # xong phát sau khi queue được tiêu thụ

        def get_busy(self):
            return self._busy

        def get_queue(self):
            return self._queued

        def stop(self):
            self._busy = False

    fake_ch = _FakeChannel()
    synth._giong_rieng = _StreamVoice()
    monkeypatch.setattr(synth, "_get_stream_channel", lambda: fake_ch)
    monkeypatch.setattr(synth, "_to_mixer_sound", lambda pcm, sr: pcm)
    monkeypatch.setattr(ss, "gTTS", lambda **_kw: (_ for _ in ()).throw(AssertionError("no cloud")))

    long_text = (
        "Chào cậu chủ. "
        + "Đây là câu rất dài vượt quá hai trăm ký tự để kiểm chứng không bị chặt giữa cụm từ " * 3
        + "Hết câu."
    )
    synth._speak_with_gtts(long_text)
    assert len(captured_texts) == 1
    assert captured_texts[0] == ss.clean_for_speech(long_text)
    assert [p[0] for p in played] == ["vol", "play", "queue"]
    assert played[1][1] == 9600   # 2 chunk đầu gộp ~200ms (>=160ms) trước khi play()


def test_speech_synth_stream_failure_does_not_fallback_to_cloud(monkeypatch):
    from voice import speech_synthesizer as ss

    synth = ss.SpeechSynthesizer.__new__(ss.SpeechSynthesizer)
    synth.engine_type = "vieneu"
    synth._speak_gen = 0
    synth.robot = False
    synth.speed = 1.0
    synth.volume = 1.0
    synth._stream_channel = None

    class _BrokenStreamVoice:
        san_sang = True

        def stream_pcm(self, text, should_stop=None):
            raise RuntimeError("boom")
            yield  # pragma: no cover

    synth._giong_rieng = _BrokenStreamVoice()
    monkeypatch.setattr(ss, "gTTS", lambda **_kw: (_ for _ in ()).throw(AssertionError("no cloud")))

    synth._speak_with_gtts("Xin chào.")
    assert synth._giong_rieng is None


def test_speech_synth_stream_emits_telemetry_landmarks(tmp_path, monkeypatch):
    import json
    import numpy as np
    import pytest
    pytest.importorskip("opentelemetry.sdk")
    from utils.telemetry import Session, measure, use_session, mark
    from voice import speech_synthesizer as ss

    synth = ss.SpeechSynthesizer.__new__(ss.SpeechSynthesizer)
    synth.engine_type = "vieneu"
    synth._speak_gen = 0
    synth.robot = False
    synth.speed = 1.0
    synth.volume = 1.0
    synth._stream_channel = None

    class _StreamVoice:
        san_sang = True

        def stream_pcm(self, text, should_stop=None):
            yield np.ones(9600, dtype=np.int16), 48000

    class _FakeChannel:
        def set_volume(self, _v):
            pass

        def play(self, _s):
            pass

        def get_busy(self):
            return False

        def get_queue(self):
            return None

        def stop(self):
            pass

    synth._giong_rieng = _StreamVoice()
    monkeypatch.setattr(synth, "_get_stream_channel", lambda: _FakeChannel())
    monkeypatch.setattr(synth, "_to_mixer_sound", lambda pcm, sr: pcm)

    session = Session(tmp_path, mode="runtime")
    with use_session(session):
        with measure("voice", "turn", scenario="test"):
            mark("response_ready")
            synth._speak_with_gtts("Xin chào.")
    session.close()
    spans = [json.loads(x) for x in (session.directory / "spans.jsonl").read_text(encoding="utf-8").splitlines()]
    turn_row = next(r for r in spans if r["attributes"]["alice.phase"] == "turn")
    assert [e["name"] for e in turn_row["events"]] == [
        "response_ready", "tts_synthesis_started", "first_audio_ready", "playback_requested"
    ]
