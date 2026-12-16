# Third-party components

RU Live Voice использует следующие сторонние компоненты. Каждый распространяется под своей лицензией.

- **Silero TTS v5.6 Russian / `silero_onnx` runtime** (`backend/vendor/silero-tts-onnx`, model files downloaded separately) — derivative of Silero TTS by Silero Team; project `some1-in-here/silero-tts-onnx`, licensed CC BY-NC-SA 4.0. Non-commercial use only. См. `backend/vendor/silero-tts-onnx/LICENSE` и `MULTILINGUAL-NOTICES.md`.
- **sherpa-onnx** — k2-fsa / Next-gen Kaldi authors; Apache-2.0. https://github.com/k2-fsa/sherpa-onnx
- **SenseVoice** — FunAudioLLM / Alibaba; модель распространяется через Hugging Face `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`; см. лицензию исходной модели.
- **NumPy** — BSD-3-Clause.
- **soundfile / libsndfile** — BSD-3-Clause / LGPL-2.1 (libsndfile).
- **num2words** — LGPL-2.1.
- **yt-dlp** — Unlicense.
- **imageio-ffmpeg / FFmpeg** — imageio-ffmpeg (BSD-2-Clause) включает сборку FFmpeg под её лицензией (GPL/LGPL, см. bundled binary).
- **uv** — Astral, MIT / Apache-2.0 (скачивается установщиком).
- **7-Zip SFX/LZMA SDK** — использовался при подготовке установщика; 7-Zip под LGPL, BSD-подобной лицензией для unRAR и др.

Расширение и оригинальный код проекта не аффилированы с YouTube, Google, Яндекс или Higgsfield AI. Названия и товарные знаки принадлежат их владельцам.
