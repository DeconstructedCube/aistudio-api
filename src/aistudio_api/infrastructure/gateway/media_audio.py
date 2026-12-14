"""PCM/WAV audio packing and chunk merging helpers for AI Studio responses."""

from __future__ import annotations

import struct

from aistudio_api.domain.models import CandidatePart, GeneratedImage


def pcm_to_wav(
    pcm_data: bytes,
    sample_rate: int = 24000,
    channels: int = 1,
    bit_depth: int = 16,
) -> bytes:
    byte_rate = sample_rate * channels * (bit_depth // 8)
    block_align = channels * (bit_depth // 8)
    data_size = len(pcm_data)
    total_size = 36 + data_size
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        total_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bit_depth,
        b"data",
        data_size,
    )
    return header + pcm_data


def is_pcm_or_wav_audio(mime: str) -> bool:
    lowered = mime.lower()
    return lowered in ("audio/wav", "audio/x-wav", "audio/l16", "audio/pcm") or (
        lowered.startswith("audio/") and "rate=24000" in lowered
    )


def merge_audio_images(images: list[GeneratedImage]) -> list[GeneratedImage]:
    if not images:
        return []
    result: list[GeneratedImage] = []
    current_audio_pcm: list[bytes] = []
    last_thought_sig = ""
    for item in images:
        if is_pcm_or_wav_audio(item.mime):
            pcm = item.data[44:] if item.data.startswith(b"RIFF") else item.data
            current_audio_pcm.append(pcm)
            if item.thought_signature:
                last_thought_sig = item.thought_signature
        else:
            if current_audio_pcm:
                merged_wav = pcm_to_wav(b"".join(current_audio_pcm), sample_rate=24000)
                result.append(
                    GeneratedImage(
                        mime="audio/wav",
                        data=merged_wav,
                        size=len(merged_wav),
                        thought_signature=last_thought_sig,
                    )
                )
                current_audio_pcm = []
                last_thought_sig = ""
            result.append(item)
    if current_audio_pcm:
        merged_wav = pcm_to_wav(b"".join(current_audio_pcm), sample_rate=24000)
        result.append(
            GeneratedImage(
                mime="audio/wav",
                data=merged_wav,
                size=len(merged_wav),
                thought_signature=last_thought_sig,
            )
        )
    return result


def merge_audio_candidate_parts(parts: list[CandidatePart]) -> list[CandidatePart]:
    if not parts:
        return []
    result: list[CandidatePart] = []
    pending_pcm: list[bytes] = []
    pending_kind = ""
    pending_thought = False
    pending_sig = ""
    pending_payload: dict[str, object] | None = None

    def _flush() -> None:
        nonlocal \
            pending_pcm, \
            pending_kind, \
            pending_thought, \
            pending_sig, \
            pending_payload
        if not pending_pcm:
            return
        merged_wav = pcm_to_wav(b"".join(pending_pcm), sample_rate=24000)
        img = GeneratedImage(
            mime="audio/wav",
            data=merged_wav,
            size=len(merged_wav),
            thought_signature=pending_sig,
        )
        result.append(
            CandidatePart(
                kind=pending_kind,
                thought=pending_thought,
                thought_signature=pending_sig,
                image=img,
                payload=pending_payload,
            )
        )
        pending_pcm = []
        pending_kind = ""
        pending_thought = False
        pending_sig = ""
        pending_payload = None

    for part in parts:
        if (
            part.kind in ("image", "reasoning_image")
            and part.image is not None
            and is_pcm_or_wav_audio(part.image.mime)
        ):
            if pending_pcm and pending_kind != part.kind:
                _flush()
            pcm = (
                part.image.data[44:]
                if part.image.data.startswith(b"RIFF")
                else part.image.data
            )
            pending_kind = part.kind
            pending_thought = part.thought
            pending_pcm.append(pcm)
            if part.thought_signature:
                pending_sig = part.thought_signature
            elif part.image.thought_signature:
                pending_sig = part.image.thought_signature
            if part.payload is not None:
                pending_payload = part.payload
            continue
        _flush()
        result.append(part)
    _flush()
    return result
