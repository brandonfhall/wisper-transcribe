import platform
from pathlib import Path
from typing import Optional

from .models import TranscriptionSegment, Word

# Model cache. _model_key is the (model_size, device, compute_type) the model
# was loaded with, as passed by the caller; a mismatch reloads, so the web
# server doesn't reuse the first job's model forever.
_model = None
_model_key: Optional[tuple] = None

# Maps standard model-size names to MLX Community HuggingFace repo IDs.
# Only used on Apple Silicon (macOS + MPS) when mlx-whisper is installed.
_MLX_MODEL_MAP = {
    "tiny": "mlx-community/whisper-tiny-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
}


def _is_mlx_available() -> bool:
    """Return True if mlx_whisper is installed.

    Uses find_spec rather than importing, because a Metal-initialising import
    can conflict with the uvicorn event loop. The real import happens inside
    _transcribe_mlx().
    """
    if platform.system() != "Darwin":
        return False
    import importlib.util
    return importlib.util.find_spec("mlx_whisper") is not None


def hotwords_text(hotwords: Optional[list[str]]) -> Optional[str]:
    """The hotwords list as the comma-separated string both backends take.

    faster-whisper's ``hotwords`` is a ``str`` (it calls ``.strip()`` on it),
    and the MLX path prefixes the same text to ``initial_prompt``. Blank
    entries are dropped; an empty result is None.
    """
    words = [w.strip() for w in (hotwords or []) if w and w.strip()]
    return ", ".join(words) or None


def _transcribe_mlx(
    audio_path: Path,
    model_size: str = "medium",
    language: Optional[str] = "en",
    initial_prompt: Optional[str] = None,
    hotwords: Optional[list[str]] = None,
) -> list[TranscriptionSegment]:
    """Transcribe using the MLX Whisper backend (Apple Silicon GPU/ANE).

    vad_filter is not supported by mlx-whisper and is silently skipped.
    hotwords are injected into initial_prompt as a comma-separated prefix,
    which nudges the model toward correct spellings via prior-context priming.
    """
    import os
    import mlx_whisper
    from tqdm import tqdm

    # The model is cached after the first run, but huggingface_hub still shows
    # a "Fetching N files" verification bar on every call. Suppress it.
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

    # Unknown sizes have no guaranteed MLX build; fail clearly here instead of
    # with an opaque Hub download error.
    repo = _MLX_MODEL_MAP.get(model_size)
    if repo is None:
        raise ValueError(
            f"No MLX-Whisper repo mapping for model size {model_size!r}. "
            f"Supported sizes: {', '.join(sorted(_MLX_MODEL_MAP))}. "
            "Use --device cpu (or device=cpu in config) to fall back to the "
            "faster-whisper backend instead."
        )
    tqdm.write(f"  Using MLX-Whisper backend ({repo})")

    # Inject hotwords into initial_prompt (mlx-whisper has no native hotwords param).
    effective_prompt = initial_prompt or ""
    hw_prefix = hotwords_text(hotwords)
    if hw_prefix:
        effective_prompt = (
            f"{hw_prefix}. {effective_prompt}".strip() if effective_prompt else hw_prefix
        )

    result = mlx_whisper.transcribe(
        str(audio_path),
        path_or_hf_repo=repo,
        language=language if language else None,
        word_timestamps=True,
        initial_prompt=effective_prompt or None,
        # False (not the default None) turns on mlx-whisper's frame-based
        # tqdm bar, which gives the web job page a real percent and ETA.
        verbose=False,
    )

    segments = []
    for seg in result.get("segments", []):
        if not seg.get("text", "").strip():
            continue
        words = [
            Word(start=w["start"], end=w["end"], text=w["word"].strip())
            for w in (seg.get("words") or [])
        ]
        segments.append(
            TranscriptionSegment(
                start=seg["start"], end=seg["end"], text=seg["text"].strip(), words=words
            )
        )
    return segments


def load_model(model_size: str, device: str, compute_type: str = "auto"):
    """Load the faster-whisper model, cached by ``_model_key``.

    The old model is dropped before the new one loads so two multi-GB models
    are never resident at once.
    """
    global _model, _model_key

    # On Windows, explicitly add PyTorch's bundled CUDA libraries to the PATH
    # so CTranslate2 (faster-whisper's backend) can find cublas64_12.dll
    import sys
    if sys.platform == "win32" and device == "cuda":
        import os
        from pathlib import Path

        search_paths = []
        # 1. Check Python site-packages (newer PyTorch splits DLLs into nvidia-* packages)
        try:
            import torch
            site_packages = Path(torch.__file__).parent.parent
            search_paths.extend([
                site_packages / "torch" / "lib",
                site_packages / "nvidia" / "cublas" / "bin",
                site_packages / "nvidia" / "cublas" / "lib",
            ])
        except ImportError:
            pass

        # 2. Check System CUDA Toolkit paths (default winget locations)
        cuda_base = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
        if cuda_base.exists():
            for version_dir in cuda_base.iterdir():
                if version_dir.is_dir():
                    search_paths.append(version_dir / "bin")

        for p in search_paths:
            if (p / "cublas64_12.dll").exists():
                os.environ["PATH"] = str(p) + os.pathsep + os.environ.get("PATH", "")
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(str(p))
                break

    if device == "cuda":
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError(
                "CUDA is not available. Your PyTorch installation may not include CUDA support.\n"
                "Reinstall with CUDA support:\n"
                "  pip install 'torch>=2.8.0' torchaudio --index-url https://download.pytorch.org/whl/cu126\n"
                "Or use --device cpu"
            )

    # CTranslate2 (faster-whisper's backend) does not support MPS.
    # Fall back to CPU so the rest of the pipeline can still use MPS.
    ct2_device = "cpu" if device == "mps" else device
    if device == "mps":
        from tqdm import tqdm
        tqdm.write("  Note: faster-whisper does not support MPS — transcription will use CPU.")

    from faster_whisper import WhisperModel
    from .config import resolve_compute_type

    ct2_compute = resolve_compute_type(compute_type, ct2_device)
    # Drop the old model first (peak memory) and clear the key so a failed
    # load leaves the cache empty, not mismatched.
    _model = None
    _model_key = None
    _model = WhisperModel(model_size, device=ct2_device, compute_type=ct2_compute)
    _model_key = (model_size, device, compute_type)
    return _model


def transcribe(
    audio_path: Path,
    model_size: str = "medium",
    device: str = "auto",
    language: Optional[str] = "en",
    compute_type: str = "auto",
    vad_filter: bool = True,
    initial_prompt: Optional[str] = None,
    hotwords: Optional[list[str]] = None,
    use_mlx: str = "auto",
) -> list[TranscriptionSegment]:
    """Transcribe audio and return a list of timestamped segments.

    On Apple Silicon (device='mps'), dispatches to the MLX Whisper backend
    when use_mlx is 'auto' (default) or 'true' and mlx-whisper is installed.
    Falls back to faster-whisper on CPU when MLX is unavailable or disabled.
    Set use_mlx='false' to always use the faster-whisper CPU path on Mac.
    """
    global _model

    from .config import get_device

    # If this thread delegates GPU work (web job), run in the warm worker so
    # Stop can terminate it. Cheap: ml_worker imports no ML library.
    from .ml_worker import delegated_call
    _delegated, _result = delegated_call(
        "transcribe", (audio_path,),
        dict(model_size=model_size, device=device, language=language,
             compute_type=compute_type, vad_filter=vad_filter,
             initial_prompt=initial_prompt, hotwords=hotwords, use_mlx=use_mlx),
    )
    if _delegated:
        return _result

    if device == "auto":
        device = get_device()

    # MLX dispatch: Apple Silicon only, when requested and available.
    if device == "mps" and use_mlx != "false":
        mlx_ok = _is_mlx_available()
        if use_mlx == "true" and not mlx_ok:
            raise RuntimeError(
                "use_mlx=true but mlx-whisper is not installed.\n"
                "Install it with: pip install 'wisper-transcribe[macos]'\n"
                "Or set use_mlx=auto in config to fall back to CPU automatically."
            )
        if mlx_ok:
            return _transcribe_mlx(
                audio_path,
                model_size=model_size,
                language=language,
                initial_prompt=initial_prompt,
                hotwords=hotwords,
            )
        # mlx not available → fall through to CPU path below

    # Reload when the parameters differ from the cached model's.
    if _model is None or _model_key != (model_size, device, compute_type):
        load_model(model_size, device, compute_type)

    # Pass samples, not the path: faster-whisper would decode the path with
    # PyAV, whose API changes have broken it before (PyAV 19).
    from .audio_utils import load_wav_for_whisper

    segments, info = _model.transcribe(
        load_wav_for_whisper(audio_path),
        language=language if language else None,
        beam_size=5,
        vad_filter=vad_filter,
        initial_prompt=initial_prompt,
        hotwords=hotwords_text(hotwords),
        word_timestamps=True,
    )

    from tqdm import tqdm

    result = []
    with tqdm(
        total=round(info.duration, 2),
        desc="  Transcribing",
        unit="s",
        mininterval=5.0,
        position=1,
        leave=False,
        bar_format="{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]",
        dynamic_ncols=True,
    ) as pbar:
        for seg in segments:
            if seg.text.strip():
                words = [
                    Word(start=w.start, end=w.end, text=w.word.strip())
                    for w in (seg.words or [])
                ]
                result.append(
                    TranscriptionSegment(
                        start=seg.start, end=seg.end, text=seg.text.strip(), words=words
                    )
                )
            # Advance the bar to this segment's end. Segment ends aren't
            # strictly monotonic, so clamp the delta to >= 0.
            delta = seg.end - pbar.n
            if delta > 0:
                pbar.update(delta)

    return result
