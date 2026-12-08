"""Compare offline ASR engines on the same labelled WAV inputs, without a microphone.

Manifest JSONL rows contain wav, optional reference text, optional speech_end_ms
and optional terms (phrases all expected to occur for a command case).
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import statistics
import time
import unicodedata
import wave

import numpy as np
import webrtcvad

from assistant.voice import MIC_LEVELS, VOICE_ENDPOINT_MS
from assistant.voice_audio import ASR_RATE, FRAME_BYTES, FRAME_MS, PcmFrames, VoskPhrase, clean_transcript, decode_sensevoice as sensevoice_pcm


def normalize(text, *, han_only=False):
    text = unicodedata.normalize('NFKC', text).casefold()
    return ''.join(char for char in text if (unicodedata.name(char, '').startswith('CJK UNIFIED IDEOGRAPH')
                                             if han_only else char.isalnum()))


def edit_distance(reference, predicted):
    previous = list(range(len(predicted) + 1))
    for index, expected in enumerate(reference, start=1):
        current = [index]
        for offset, actual in enumerate(predicted, start=1):
            current.append(min(current[-1] + 1, previous[offset] + 1,
                               previous[offset - 1] + (expected != actual)))
        previous = current
    return previous[-1]


def read_wav(path):
    with wave.open(str(path), 'rb') as source:
        rate, channels, length = source.getframerate(), source.getnchannels(), source.getnframes()
        if (source.getsampwidth() != 2 or not 8000 <= rate <= 96000 or not 1 <= channels <= 8
                or not 0 < length <= 30 * rate):
            raise ValueError(f'Expected a 16-bit PCM WAV of up to 30 seconds: {path.name}')
        resampler = PcmFrames(rate, channels)
        frames = resampler.feed(source.readframes(length) + bytes(rate * channels // 2))  # Flush the filter with silence.
    return frames[:math.ceil(length * 1000 / (rate * FRAME_MS))]


def replay_vosk(model, frames, *, baseline=False, final_decoder=None, sensitivity=None):
    import vosk

    decoder = vosk.KaldiRecognizer(model, ASR_RATE)
    if baseline:
        raw = b''.join(frames)
        block_bytes = 8000  # 0.1.19 uses 4,000 input samples per callback.
        chunks = [raw[offset:offset + block_bytes].ljust(block_bytes, b'\0')
                  for offset in range(0, len(raw), block_bytes)]

        def feed(frame):
            return json.loads(decoder.Result()).get('text', '') if decoder.AcceptWaveform(frame) else None

        block_ms = 250
    else:
        phrase = VoskPhrase(decoder, final_decoder=final_decoder, min_level=MIC_LEVELS.get(sensitivity),
                            endpoint_ms=VOICE_ENDPOINT_MS if sensitivity else 1000)
        chunks, feed, block_ms = frames, phrase.feed, FRAME_MS
    outputs = []
    compute_ms = clock_ms = 0.0
    final_ms = None
    for index, chunk in enumerate(chunks, start=1):
        start = time.perf_counter()
        text = feed(chunk)
        duration = (time.perf_counter() - start) * 1000
        compute_ms += duration
        clock_ms = max(clock_ms, index * block_ms) + duration
        if text and text.strip():
            outputs.append(text)
            final_ms = clock_ms
    return clean_transcript(' '.join(outputs)), compute_ms, final_ms


def decode_sensevoice(decoder, frames, end_ms):
    # The offline model receives the same clip when the one-second endpoint closes.
    start = time.perf_counter()
    text = clean_transcript(sensevoice_pcm(decoder, b''.join(frames)))
    compute_ms = (time.perf_counter() - start) * 1000
    return text, compute_ms, max(len(frames) * FRAME_MS, end_ms + 1000) + compute_ms if text else None


def summarize(rows):
    counts = Counter()
    endpoint = []
    for row in rows:
        reference = normalize(row['reference'], han_only=True) if row['reference'] is not None else ''
        actual = normalize(row['text'], han_only=True)
        counts['samples'] += 1
        counts['labelled_cases'] += row['reference'] is not None
        counts['empty'] += not normalize(row['text'])
        counts['han_characters'] += len(reference)
        counts['han_edits'] += edit_distance(reference, actual) if reference else 0
        if row['command_hit'] is not None:
            counts['command_cases'] += 1
            counts['command_hits'] += row['command_hit']
        if row['end_to_final_ms'] is not None:
            endpoint.append(row['end_to_final_ms'])
    endpoint.sort()
    return {
        **{key: counts[key] for key in ('samples', 'labelled_cases', 'empty', 'han_characters', 'han_edits',
                                       'command_cases', 'command_hits')},
        'empty_rate': counts['empty'] / counts['samples'],
        'han_cer': counts['han_edits'] / counts['han_characters'] if counts['han_characters'] else None,
        'command_hit_rate': counts['command_hits'] / counts['command_cases'] if counts['command_cases'] else None,
        'end_to_final_ms': {'observations': len(endpoint),
                            'p50': round(statistics.median(endpoint), 1) if endpoint else None,
                            'p95': round(endpoint[math.ceil(len(endpoint) * .95) - 1], 1) if endpoint else None},
        'decoding_cpu_wall_ms_p50': round(statistics.median(row['decoding_ms'] for row in rows), 1),
    }


def run(manifest, vosk_dir, sensevoice_model, sensevoice_tokens):
    decoders, loaded = {}, {}
    if vosk_dir:
        import vosk

        vosk.SetLogLevel(-1)
        start = time.perf_counter()
        model = vosk.Model(str(vosk_dir))
        loaded['vosk'] = round((time.perf_counter() - start) * 1000, 1)
        decoders['vosk_0_1_19'] = lambda frames, end: replay_vosk(model, frames, baseline=True)
        decoders['vosk_current'] = lambda frames, end: replay_vosk(model, frames)
    if sensevoice_model:
        import sherpa_onnx

        start = time.perf_counter()
        sensevoice = sherpa_onnx.OfflineRecognizer.from_sense_voice(model=str(sensevoice_model),
                    tokens=str(sensevoice_tokens), language='zh', use_itn=False, num_threads=2)
        loaded['sensevoice_int8'] = round((time.perf_counter() - start) * 1000, 1)
        decoders['sensevoice_int8'] = lambda frames, end: decode_sensevoice(sensevoice, frames, end)
        if vosk_dir:
            def hybrid(frames, end, sensitivity=None):
                return replay_vosk(model, frames, sensitivity=sensitivity,
                                   final_decoder=lambda pcm: sensevoice_pcm(sensevoice, pcm))

            decoders.update(sensevoice_desktop=hybrid, sensevoice_quiet_before=hybrid,
                            sensevoice_headset=lambda frames, end: hybrid(frames, end, 'headset'),
                            sensevoice_quiet_headset=lambda frames, end: hybrid(frames, end, 'headset'),
                            sensevoice_quiet_strict=lambda frames, end: hybrid(frames, end, 'strict'))

    results = {name: [] for name in decoders}
    for line in manifest.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        sample = json.loads(line)
        wav = manifest.parent / sample['wav']
        frames = read_wav(wav)
        quieter = [(np.frombuffer(frame, dtype='<i2') * .1).astype('<i2').tobytes() for frame in frames]
        end_ms = sample.get('speech_end_ms')
        if end_ms is None:
            is_speech = webrtcvad.Vad(1).is_speech
            end_ms = max((index * FRAME_MS for index, frame in enumerate(frames, start=1) if is_speech(frame, ASR_RATE)),
                         default=None)
        if end_ms is not None and not 0 < end_ms <= len(frames) * FRAME_MS:
            raise ValueError(f'Invalid speech_end_ms: {wav.name}')
        terms = [normalize(term) for term in sample.get('terms', [])]
        if not all(terms):
            raise ValueError(f'Command terms must contain letters or numbers: {wav.name}')
        for name, decode in decoders.items():
            input_frames = quieter if name.startswith('sensevoice_quiet_') else frames
            extended = input_frames if name == 'sensevoice_int8' else input_frames + [bytes(FRAME_BYTES)] * (2000 // FRAME_MS)
            text, elapsed, final_ms = decode(extended, end_ms or len(frames) * FRAME_MS)
            results[name].append({'wav': wav.name, 'reference': sample.get('text'), 'text': text,
                'command_hit': all(term in normalize(text) for term in terms) if terms else None,
                'speech_end_source': 'label' if 'speech_end_ms' in sample else 'vad_estimate',
                'end_to_final_ms': round(final_ms - end_ms, 1) if final_ms is not None and end_ms is not None else None,
                'decoding_ms': round(elapsed, 1)})
    if not next(iter(results.values())):
        raise ValueError('Manifest contains no audio cases')
    return {'scope': 'WAV replay with estimated capture timing. Quiet profiles reduce the same PCM by 20 dB; '
                     'they do not simulate room acoustics or speaker identity. No microphone or network.',
            'model_load_ms': loaded,
            'engines': {name: {'metrics': summarize(rows), 'cases': rows} for name, rows in results.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--vosk-model', type=Path)
    parser.add_argument('--sensevoice-model', type=Path)
    parser.add_argument('--sensevoice-tokens', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if bool(args.sensevoice_model) != bool(args.sensevoice_tokens) or not (args.vosk_model or args.sensevoice_model):
        parser.error('Specify a Vosk model, a SenseVoice model and tokens, or both.')
    report = run(args.manifest, args.vosk_model, args.sensevoice_model, args.sensevoice_tokens)
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
    print(json.dumps({name: item['metrics'] for name, item in report['engines'].items()}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
