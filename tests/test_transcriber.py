from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from wisper_transcribe.models import TranscriptionSegment, Word


def _make_mock_segment(start, end, text, words=None):
    seg = MagicMock()
    seg.start = start
    seg.end = end
    seg.text = f" {text} "  # whisper typically pads with spaces
    seg.words = words
    return seg


def _make_mock_word(start, end, text):
    w = MagicMock()
    w.start = start
    w.end = end
    w.word = text  # faster-whisper Word objects carry a leading space
    return w


@pytest.fixture(autouse=True)
def _fake_wav_samples():
    """The tests pass a path that doesn't exist; stand in for reading it."""
    with patch(
        "wisper_transcribe.audio_utils.load_wav_for_whisper",
        return_value=np.zeros(16000, dtype=np.float32),
    ) as m:
        yield m


def _make_mock_info(duration: float = 10.0):
    info = MagicMock()
    info.duration = duration
    return info


@patch("wisper_transcribe.transcriber._model", None)
@patch("wisper_transcribe.transcriber.WhisperModel", create=True)
def test_transcribe_returns_segments(mock_whisper_cls):
    mock_model = MagicMock()
    mock_whisper_cls.return_value = mock_model

    raw_segments = [
        _make_mock_segment(0.0, 3.0, "Hello world"),
        _make_mock_segment(3.0, 6.0, "This is a test"),
    ]
    mock_model.transcribe.return_value = (iter(raw_segments), _make_mock_info(6.0))

    with patch("wisper_transcribe.transcriber.WhisperModel", mock_whisper_cls):
        import wisper_transcribe.transcriber as t
        t._model = None

        with patch("faster_whisper.WhisperModel", mock_whisper_cls):
            t._model = mock_model
            t._model_key = ("tiny", "cpu", "auto")
            result = t.transcribe(Path("fake.wav"), model_size="tiny", device="cpu")

    assert len(result) == 2
    assert isinstance(result[0], TranscriptionSegment)
    assert result[0].text == "Hello world"
    assert result[0].start == 0.0
    assert result[1].text == "This is a test"


@patch("wisper_transcribe.transcriber._model", None)
def test_transcribe_filters_empty_segments():
    mock_model = MagicMock()
    raw_segments = [
        _make_mock_segment(0.0, 1.0, "Real text"),
        _make_mock_segment(1.0, 2.0, "   "),  # whitespace only
        _make_mock_segment(2.0, 3.0, "More text"),
    ]
    mock_model.transcribe.return_value = (iter(raw_segments), _make_mock_info(3.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    result = t.transcribe(Path("fake.wav"), device="cpu")
    texts = [r.text for r in result]
    assert "Real text" in texts
    assert "More text" in texts
    assert "" not in texts
    assert len(result) == 2


def test_transcribe_non_monotonic_segments_do_not_crash_progress_bar():
    """pbar.update(seg.end - pbar.n) goes negative when a later
    segment ends before an earlier one (non-monotonic segment stream) --
    must clamp to >= 0 instead of passing a negative delta to tqdm."""
    mock_model = MagicMock()
    raw_segments = [
        _make_mock_segment(0.0, 5.0, "First"),
        _make_mock_segment(1.0, 2.0, "Out of order, ends earlier"),
        _make_mock_segment(5.0, 8.0, "Back on track"),
    ]
    mock_model.transcribe.return_value = (iter(raw_segments), _make_mock_info(8.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    # Must not raise even though the second segment's delta is negative.
    result = t.transcribe(Path("fake.wav"), device="cpu")
    assert len(result) == 3


def test_transcribe_passes_word_timestamps():
    """word_timestamps=True is forwarded to model.transcribe()."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu")
    _, kwargs = mock_model.transcribe.call_args
    assert kwargs.get("word_timestamps") is True


def test_transcribe_passes_samples_not_path(_fake_wav_samples):
    """faster-whisper gets the decoded array, so it never opens the file with PyAV."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu")
    _fake_wav_samples.assert_called_once_with(Path("fake.wav"))
    args, _ = mock_model.transcribe.call_args
    assert args[0] is _fake_wav_samples.return_value


def test_transcribe_captures_words_onto_segments():
    """Mocked word objects (.start/.end/.word) land as Word entries on the
    resulting TranscriptionSegment, with the leading space stripped."""
    mock_model = MagicMock()
    words = [
        _make_mock_word(0.0, 0.5, " Hello "),
        _make_mock_word(0.5, 1.0, " world "),
    ]
    raw_segments = [_make_mock_segment(0.0, 1.0, "Hello world", words=words)]
    mock_model.transcribe.return_value = (iter(raw_segments), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    result = t.transcribe(Path("fake.wav"), device="cpu")

    assert len(result) == 1
    assert result[0].words is not None
    assert len(result[0].words) == 2
    assert all(isinstance(w, Word) for w in result[0].words)
    assert result[0].words[0].text == "Hello"
    assert result[0].words[0].start == 0.0
    assert result[0].words[0].end == 0.5
    assert result[0].words[1].text == "world"


def test_transcribe_segment_with_words_none_does_not_crash():
    """A mocked segment with words=None (degenerate/older mock) doesn't crash."""
    mock_model = MagicMock()
    raw_segments = [_make_mock_segment(0.0, 1.0, "Hello world", words=None)]
    mock_model.transcribe.return_value = (iter(raw_segments), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    result = t.transcribe(Path("fake.wav"), device="cpu")

    assert len(result) == 1
    assert result[0].words == []


def test_load_model_passes_compute_type():
    """load_model resolves 'auto' and forwards the concrete value to WhisperModel."""
    with patch("faster_whisper.WhisperModel") as mock_cls:
        mock_cls.return_value = MagicMock()
        import wisper_transcribe.transcriber as t
        t._model = None
        t.load_model("tiny", "cpu", compute_type="int8")
        _, kwargs = mock_cls.call_args
        assert kwargs.get("compute_type") == "int8"
        t._model = None


def test_load_model_resolves_auto_cpu():
    """compute_type='auto' on CPU resolves to 'int8'."""
    with patch("faster_whisper.WhisperModel") as mock_cls:
        mock_cls.return_value = MagicMock()
        import wisper_transcribe.transcriber as t
        t._model = None
        t.load_model("tiny", "cpu", compute_type="auto")
        _, kwargs = mock_cls.call_args
        assert kwargs.get("compute_type") == "int8"
        t._model = None


def test_load_model_cuda_not_available_raises():
    """load_model raises RuntimeError when CUDA is requested but not available."""
    mock_torch = MagicMock()
    mock_torch.cuda.is_available.return_value = False
    # Provide __file__ so the Windows DLL search path logic doesn't crash
    mock_torch.__file__ = "/fake/torch/__init__.py"

    with patch.dict("sys.modules", {"torch": mock_torch}):
        import wisper_transcribe.transcriber as t
        t._model = None
        with pytest.raises(RuntimeError, match="CUDA is not available"):
            t.load_model("tiny", "cuda")
        t._model = None


def test_load_model_mps_falls_back_to_cpu():
    """MPS device should use CPU for CTranslate2 since it doesn't support MPS."""
    with patch("faster_whisper.WhisperModel") as mock_cls:
        mock_cls.return_value = MagicMock()
        import wisper_transcribe.transcriber as t
        t._model = None
        t.load_model("tiny", "mps", compute_type="auto")
        args, kwargs = mock_cls.call_args
        assert kwargs.get("device") == "cpu"  # MPS falls back to CPU
        t._model = None


def test_transcribe_passes_hotwords():
    """hotwords reach model.transcribe() as one string: faster-whisper's
    ``hotwords`` is a str and calls .strip() on it, so a list crashes."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu", hotwords=["Kyra", "Golarion"])
    _, kwargs = mock_model.transcribe.call_args
    assert kwargs.get("hotwords") == "Kyra, Golarion"


def test_faster_whisper_hotwords_parameter_is_a_string():
    """Pin the contract hotwords_text() serves: if faster-whisper ever takes a
    list, this fails and the join can go."""
    import inspect

    from faster_whisper import WhisperModel

    annotation = str(inspect.signature(WhisperModel.transcribe).parameters["hotwords"].annotation)
    assert "str" in annotation and "List" not in annotation and "list" not in annotation


def test_hotwords_text_joins_and_drops_blanks():
    from wisper_transcribe.transcriber import hotwords_text

    assert hotwords_text(["Kyra", " Golarion ", "", "  "]) == "Kyra, Golarion"
    assert hotwords_text([]) is None
    assert hotwords_text(None) is None
    assert hotwords_text(["  "]) is None


def test_transcribe_passes_initial_prompt():
    """initial_prompt parameter is forwarded to model.transcribe()."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu", initial_prompt="Hello world")
    _, kwargs = mock_model.transcribe.call_args
    assert kwargs.get("initial_prompt") == "Hello world"


def test_transcribe_passes_vad_filter_true():
    """vad_filter=True is forwarded to model.transcribe()."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu", vad_filter=True)
    _, kwargs = mock_model.transcribe.call_args
    assert kwargs.get("vad_filter") is True


def test_transcribe_passes_vad_filter_false():
    """vad_filter=False is forwarded to model.transcribe()."""
    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    import wisper_transcribe.transcriber as t
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    t.transcribe(Path("fake.wav"), device="cpu", vad_filter=False)
    _, kwargs = mock_model.transcribe.call_args
    assert kwargs.get("vad_filter") is False


# ---------------------------------------------------------------------------
# MLX-Whisper backend tests
# ---------------------------------------------------------------------------

def test_is_mlx_available_false_on_non_darwin():
    """_is_mlx_available() always returns False on non-macOS platforms."""
    import wisper_transcribe.transcriber as t
    with patch("wisper_transcribe.transcriber.platform.system", return_value="Linux"):
        assert t._is_mlx_available() is False


def test_is_mlx_available_false_when_package_not_found():
    """_is_mlx_available() returns False when mlx_whisper is not installed."""
    import wisper_transcribe.transcriber as t
    with patch("wisper_transcribe.transcriber.platform.system", return_value="Darwin"):
        with patch("importlib.util.find_spec", return_value=None):
            assert t._is_mlx_available() is False


def test_transcribe_dispatches_to_mlx_on_mps():
    """transcribe() routes to _transcribe_mlx when device=mps and mlx is available."""
    import wisper_transcribe.transcriber as t

    fake_result = [TranscriptionSegment(0.0, 3.0, "Hello")]
    with patch.object(t, "_is_mlx_available", return_value=True):
        with patch.object(t, "_transcribe_mlx", return_value=fake_result) as mock_mlx:
            result = t.transcribe(Path("fake.wav"), device="mps", use_mlx="auto")

    mock_mlx.assert_called_once()
    assert result == fake_result


def test_transcribe_skips_mlx_when_use_mlx_false():
    """use_mlx='false' bypasses MLX even on MPS — uses faster-whisper CPU path."""
    import wisper_transcribe.transcriber as t

    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))
    t._model = mock_model
    t._model_key = ("medium", "mps", "auto")

    with patch.object(t, "_is_mlx_available", return_value=True):
        with patch.object(t, "_transcribe_mlx") as mock_mlx:
            t.transcribe(Path("fake.wav"), device="mps", use_mlx="false")

    mock_mlx.assert_not_called()
    mock_model.transcribe.assert_called_once()


def test_transcribe_falls_back_to_cpu_when_mlx_unavailable():
    """When MLX is not installed, MPS device falls back to faster-whisper on CPU."""
    import wisper_transcribe.transcriber as t

    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))
    t._model = mock_model
    t._model_key = ("medium", "mps", "auto")

    with patch.object(t, "_is_mlx_available", return_value=False):
        with patch.object(t, "_transcribe_mlx") as mock_mlx:
            t.transcribe(Path("fake.wav"), device="mps", use_mlx="auto")

    mock_mlx.assert_not_called()
    mock_model.transcribe.assert_called_once()


def test_transcribe_mlx_required_raises_when_unavailable():
    """use_mlx='true' raises RuntimeError when mlx-whisper is not installed."""
    import wisper_transcribe.transcriber as t

    with patch.object(t, "_is_mlx_available", return_value=False):
        with pytest.raises(RuntimeError, match="mlx-whisper is not installed"):
            t.transcribe(Path("fake.wav"), device="mps", use_mlx="true")


def test_transcribe_mlx_segment_mapping():
    """_transcribe_mlx maps mlx_whisper output dict to TranscriptionSegment objects."""
    import wisper_transcribe.transcriber as t

    mlx_output = {
        "segments": [
            {"start": 0.0, "end": 3.5, "text": " Hello world "},
            {"start": 3.5, "end": 7.0, "text": "  "},          # whitespace — filtered out
            {"start": 7.0, "end": 10.0, "text": " Roll for initiative "},
        ]
    }

    mock_mlx = MagicMock()
    mock_mlx.transcribe.return_value = mlx_output

    with patch.dict("sys.modules", {"mlx_whisper": mock_mlx}):
        with patch("wisper_transcribe.transcriber.platform.system", return_value="Darwin"):
            result = t._transcribe_mlx(Path("fake.wav"), model_size="medium")

    assert len(result) == 2
    assert result[0].start == 0.0
    assert result[0].end == 3.5
    assert result[0].text == "Hello world"
    assert result[1].text == "Roll for initiative"


def test_transcribe_mlx_injects_hotwords_into_prompt():
    """_transcribe_mlx injects hotwords as initial_prompt prefix when no prompt given."""
    import wisper_transcribe.transcriber as t

    mlx_output = {"segments": []}
    mock_mlx = MagicMock()
    mock_mlx.transcribe.return_value = mlx_output

    with patch.dict("sys.modules", {"mlx_whisper": mock_mlx}):
        with patch("wisper_transcribe.transcriber.platform.system", return_value="Darwin"):
            t._transcribe_mlx(
                Path("fake.wav"),
                model_size="medium",
                hotwords=["Kyra", "Golarion"],
            )

    _, kwargs = mock_mlx.transcribe.call_args
    assert "Kyra" in kwargs.get("initial_prompt", "")
    assert "Golarion" in kwargs.get("initial_prompt", "")


def test_transcribe_mlx_unmapped_model_size_raises_clear_error():
    """An unmapped model size must raise a clear ValueError instead of
    falling back to a guessed `mlx-community/whisper-{size}-mlx` repo name
    that would 404 against the Hub."""
    import wisper_transcribe.transcriber as t

    mock_mlx = MagicMock()
    with patch.dict("sys.modules", {"mlx_whisper": mock_mlx}):
        with patch("wisper_transcribe.transcriber.platform.system", return_value="Darwin"):
            with pytest.raises(ValueError, match="No MLX-Whisper repo mapping"):
                t._transcribe_mlx(Path("fake.wav"), model_size="distil-large-v3")
    mock_mlx.transcribe.assert_not_called()


def test_transcribe_mlx_not_dispatched_on_non_mps():
    """MLX is never used when device is cpu or cuda, regardless of use_mlx."""
    import wisper_transcribe.transcriber as t

    mock_model = MagicMock()
    mock_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))
    t._model = mock_model
    t._model_key = ("medium", "cpu", "auto")

    with patch.object(t, "_is_mlx_available", return_value=True):
        with patch.object(t, "_transcribe_mlx") as mock_mlx:
            t.transcribe(Path("fake.wav"), device="cpu", use_mlx="auto")

    mock_mlx.assert_not_called()


# ---------------------------------------------------------------------------
# Model cache keyed by (model_size, device, compute_type)
# ---------------------------------------------------------------------------

def test_load_model_sets_cache_key():
    """load_model records the raw parameters it was called with as the cache key."""
    with patch("faster_whisper.WhisperModel") as mock_cls:
        mock_cls.return_value = MagicMock()
        import wisper_transcribe.transcriber as t
        t._model = None
        t._model_key = None
        t.load_model("tiny", "cpu", compute_type="int8")
        assert t._model_key == ("tiny", "cpu", "int8")
        t._model = None
        t._model_key = None


def test_transcribe_reloads_on_parameter_change():
    """A cached model loaded with different parameters is NOT reused —
    transcribe() reloads when (model_size, device, compute_type) changes."""
    import wisper_transcribe.transcriber as t

    stale_model = MagicMock()
    stale_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))
    t._model = stale_model
    t._model_key = ("small", "cpu", "auto")

    fresh_model = MagicMock()
    fresh_model.transcribe.return_value = (iter([]), _make_mock_info(1.0))

    def _install(model_size, device, compute_type):
        t._model = fresh_model
        t._model_key = (model_size, device, compute_type)
        return fresh_model

    with patch.object(t, "load_model", side_effect=_install) as mock_load:
        t.transcribe(Path("fake.wav"), model_size="medium", device="cpu")

    mock_load.assert_called_once_with("medium", "cpu", "auto")
    fresh_model.transcribe.assert_called_once()
    stale_model.transcribe.assert_not_called()
    t._model = None
    t._model_key = None


def test_transcribe_reuses_model_on_matching_key():
    """A cached model whose key matches the requested params is reused."""
    import wisper_transcribe.transcriber as t

    cached = MagicMock()
    cached.transcribe.return_value = (iter([]), _make_mock_info(1.0))
    t._model = cached
    t._model_key = ("medium", "cpu", "auto")

    with patch.object(t, "load_model") as mock_load:
        t.transcribe(Path("fake.wav"), model_size="medium", device="cpu")

    mock_load.assert_not_called()
    cached.transcribe.assert_called_once()
    t._model = None
    t._model_key = None


def test_transcribe_mlx_enables_progress_bar():
    """verbose=False (not None) turns on mlx-whisper's tqdm bar, which the job page parses."""
    import wisper_transcribe.transcriber as t

    mock_mlx = MagicMock()
    mock_mlx.transcribe.return_value = {"segments": []}
    with patch.dict("sys.modules", {"mlx_whisper": mock_mlx}):
        t._transcribe_mlx(Path("fake.wav"), model_size="medium")
    assert mock_mlx.transcribe.call_args.kwargs["verbose"] is False
