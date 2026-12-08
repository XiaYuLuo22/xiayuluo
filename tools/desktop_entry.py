"""PyInstaller entry point; never includes user configuration or memory data."""
from multiprocessing import freeze_support
import os
from pathlib import Path
import sys
import traceback


def run():
    freeze_support()
    smoke = os.environ.get('ASSISTANT_PACKAGED_SMOKE') == '1' and '--serve' in sys.argv
    try:
        from assistant.__main__ import main
        if smoke and getattr(sys, 'frozen', False):
            import sounddevice  # Verify the bundled PortAudio DLL without opening any device.
            import vosk
            from assistant.character_voice import CharacterVoice
            from assistant.voice import model_directory
            from assistant.voice_audio import ASR_RATE, PcmFrames, VoskPhrase, sensevoice_decoder

            vosk.SetLogLevel(-1)
            model = vosk.Model(str(model_directory()))
            phrase = VoskPhrase(vosk.KaldiRecognizer(model, ASR_RATE))
            frames = PcmFrames(48000, 2).feed(bytes(48000 * 4))
            if not frames or any(phrase.feed(frame) is not None for frame in frames):
                raise RuntimeError('Packaged microphone resampling or silence recognition failed.')
            decode = sensevoice_decoder(model_directory().parent / 'sensevoice-model')
            if not isinstance(decode(b''.join(frames)), str):
                raise RuntimeError('Packaged SenseVoice final decoding failed.')
            character = CharacterVoice()
            samples = character.render('你好，我是夏鱼洛。')
            if not character.sample_rate <= len(samples) <= character.sample_rate * 8 or not (abs(samples).max() > .025):
                raise RuntimeError('The packaged character voice did not synthesize audible speech.')
        return main()
    except BaseException:
        # This diagnostic is only for an isolated build smoke run. Normal user
        # launches retain the original exception behavior and create no report.
        if smoke:
            diagnostic = traceback.format_exc()
            try:
                with (Path.cwd() / "packaged-smoke-error.txt").open("x", encoding="utf-8") as output:
                    output.write(diagnostic)
            except OSError:
                pass  # Never replace a pre-existing file or conceal the exception.
        raise


if __name__ == "__main__":
    raise SystemExit(run())
