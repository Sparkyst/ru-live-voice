#!/bin/bash
# RU Live Voice — installer for macOS (Apple Silicon, macOS 14+).
# Usage (Terminal):
#   curl -fsSL https://raw.githubusercontent.com/Sparkyst/ru-live-voice/main/installer/install_mac.sh | bash
# Options via environment: RULIVE_INSTALL_DIR (default ~/RULiveVoice),
#   RULIVE_VERSION (git tag, default below), RULIVE_NO_OPEN=1, RULIVE_NO_SHORTCUTS=1, RULIVE_SKIP_BACKEND=1
set -euo pipefail

VERSION="${RULIVE_VERSION:-v0.5.0}"
REPO="Sparkyst/ru-live-voice"
INSTALL_DIR="${RULIVE_INSTALL_DIR:-$HOME/RULiveVoice}"
UV_URL="https://github.com/astral-sh/uv/releases/download/0.12.17/uv-aarch64-apple-darwin.tar.gz"
UV_SHA="85f00cbdc6dd3e97eba4c31b4d014375a9fdfe8f570023b84e5102fc3456896b"
DENO_URL="https://github.com/denoland/deno/releases/download/v2.9.9/deno-aarch64-apple-darwin.zip"
DENO_SHA="09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f"
SILERO_URL="https://github.com/some1-in-here/silero-tts-onnx/releases/download/v0.10.0/silero-v5_6_ru-onnx-48000.zip"
SILERO_SHA="8f483047e0744022e7bd30a5955f66260710aadee055c7c7f1da02ecf930ab2d"
SV_BASE="https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07"
SV_MODEL_SHA="c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"
SV_TOKENS_SHA="f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"

say()  { printf '%s\n' "$*"; }
step() { printf '\n=== %s ===\n' "$*"; }
fail() { printf '\nОШИБКА: %s\n' "$*" >&2; exit 1; }

sha_ok() { [ -f "$1" ] && [ "$(shasum -a 256 "$1" | cut -d' ' -f1)" = "$2" ]; }
fetch() { # url target sha label
  if sha_ok "$2" "$3"; then say "  $4: уже скачан"; return; fi
  say "  скачиваю $4…"
  curl -fL --retry 3 -C - -o "$2.part" "$1" || curl -fL --retry 3 -o "$2.part" "$1" || fail "не удалось скачать $4"
  mv "$2.part" "$2"
  sha_ok "$2" "$3" || { rm -f "$2"; fail "контрольная сумма $4 не совпала — запустите установку ещё раз"; }
}

say '==============================================================='
say '  RU Live Voice — установка для macOS (Chrome / Яндекс Браузер)'
say '==============================================================='
[ "$(uname -s)" = "Darwin" ] || fail 'этот установщик только для macOS. Для Windows — RULiveVoice-Setup.exe.'
[ "$(uname -m)" = "arm64" ] || fail 'нужен Mac на Apple Silicon (M1 и новее). Intel-Mac не поддерживается.'
MAJOR="$(sw_vers -productVersion | cut -d. -f1)"
[ "$MAJOR" -ge 14 ] || fail "нужна macOS 14 Sonoma или новее (у вас $(sw_vers -productVersion))."
say "Папка установки: $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"

step '1/5. Скачиваю расширение и движок'
SRC="$(mktemp -d)"; trap 'rm -rf "$SRC"' EXIT
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -n "$HERE" ] && [ -f "$HERE/../extension/manifest.json" ] && [ -f "$HERE/../backend/live_translate.py" ]; then
  say '  беру файлы из локальной копии репозитория'
  ROOT="$HERE/.."
else
  curl -fsSL "https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz" | tar xz -C "$SRC" || fail "не удалось скачать $VERSION"
  ROOT="$(find "$SRC" -mindepth 1 -maxdepth 1 -type d | head -1)"
fi
rm -rf "$INSTALL_DIR/extension"; cp -R "$ROOT/extension" "$INSTALL_DIR/extension"
OLD_CFG=""; [ -f "$INSTALL_DIR/app/config.json" ] && OLD_CFG="$(cat "$INSTALL_DIR/app/config.json")"
rm -rf "$INSTALL_DIR/app"; cp -R "$ROOT/backend" "$INSTALL_DIR/app"
find "$INSTALL_DIR/app" -name __pycache__ -type d -prune -exec rm -rf {} +
if [ -n "$OLD_CFG" ]; then printf '%s\n' "$OLD_CFG" > "$INSTALL_DIR/app/config.json"; else printf '{}\n' > "$INSTALL_DIR/app/config.json"; fi
say "  расширение: $INSTALL_DIR/extension"

if [ "${RULIVE_SKIP_BACKEND:-0}" != "1" ]; then
  step '2/5. Ставлю изолированный Python 3.11 и зависимости'
  mkdir -p "$INSTALL_DIR/bin"
  UV="$INSTALL_DIR/bin/uv"
  if [ ! -x "$UV" ]; then
    fetch "$UV_URL" "$INSTALL_DIR/bin/uv.tar.gz" "$UV_SHA" 'uv'
    tar xzf "$INSTALL_DIR/bin/uv.tar.gz" -C "$INSTALL_DIR/bin" --strip-components 1
    rm -f "$INSTALL_DIR/bin/uv.tar.gz" "$INSTALL_DIR/bin/uvx"
  fi
  DENO="$INSTALL_DIR/bin/deno"
  if [ ! -x "$DENO" ]; then
    fetch "$DENO_URL" "$INSTALL_DIR/bin/deno.zip" "$DENO_SHA" 'Deno 2.9.9 (JS-runtime для YouTube)'
    rm -rf "$INSTALL_DIR/bin/deno_extract"
    mkdir -p "$INSTALL_DIR/bin/deno_extract"
    unzip -q "$INSTALL_DIR/bin/deno.zip" -d "$INSTALL_DIR/bin/deno_extract"
    DENO_FOUND="$(find "$INSTALL_DIR/bin/deno_extract" -type f -name deno -print -quit)"
    [ -n "$DENO_FOUND" ] || fail 'в архиве Deno не найден исполняемый файл deno'
    cp "$DENO_FOUND" "$DENO"
    chmod +x "$DENO"
    rm -rf "$INSTALL_DIR/bin/deno_extract" "$INSTALL_DIR/bin/deno.zip"
  fi
  export UV_PYTHON_INSTALL_DIR="$INSTALL_DIR/runtime/python" UV_CACHE_DIR="$INSTALL_DIR/.uv-cache" UV_LINK_MODE=copy
  if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
    "$UV" python install 3.11 --no-bin
    "$UV" venv --python 3.11 --python-preference only-managed "$INSTALL_DIR/venv"
  fi
  "$UV" pip install --python "$INSTALL_DIR/venv/bin/python" -r "$INSTALL_DIR/app/requirements.txt"
  "$UV" cache clean >/dev/null 2>&1 || true; rm -rf "$UV_CACHE_DIR"

  step '3/5. Скачиваю модели (≈390 МБ)'
  M="$INSTALL_DIR/models"; mkdir -p "$M/silero" "$M/sensevoice"
  if [ ! -f "$M/silero/v5_6_ru/bundle-v5_6_ru.json" ]; then
    fetch "$SILERO_URL" "$M/silero/v5_6_ru.zip" "$SILERO_SHA" 'Silero v5.6 RU (155 МБ)'
    rm -rf "$M/silero/v5_6_ru"; mkdir -p "$M/silero/v5_6_ru"
    unzip -q "$M/silero/v5_6_ru.zip" -d "$M/silero/v5_6_ru"; rm -f "$M/silero/v5_6_ru.zip"
  fi
  fetch "$SV_BASE/model.int8.onnx" "$M/sensevoice/model.int8.onnx" "$SV_MODEL_SHA" 'SenseVoice int8 (228 МБ)'
  fetch "$SV_BASE/tokens.txt" "$M/sensevoice/tokens.txt" "$SV_TOKENS_SHA" 'SenseVoice tokens'
else
  step '2/5 и 3/5 пропущены (RULIVE_SKIP_BACKEND=1)'
fi

step '4/5. Создаю ярлыки запуска'
cat > "$INSTALL_DIR/start_backend.command" <<EOF
#!/bin/bash
export RULIVE_HOME="$INSTALL_DIR/"
"$INSTALL_DIR/venv/bin/python" -u "$INSTALL_DIR/app/run_ru_live_voice.py"
EOF
cat > "$INSTALL_DIR/stop_backend.command" <<EOF
#!/bin/bash
F="$INSTALL_DIR/run_pids.json"
if [ -f "\$F" ]; then
  for p in \$(grep -o '[0-9][0-9]*' "\$F"); do kill "\$p" 2>/dev/null || true; done
  rm -f "\$F"
fi
echo 'RU Live Voice остановлен.'
EOF
chmod +x "$INSTALL_DIR/start_backend.command" "$INSTALL_DIR/stop_backend.command"
# Native messaging: the extension starts/stops the engine by itself.
mkdir -p "$INSTALL_DIR/native"
cat > "$INSTALL_DIR/native/rulv_host.sh" <<EOF
#!/bin/bash
exec "$INSTALL_DIR/venv/bin/python" -u "$INSTALL_DIR/app/native_host.py" "\$@"
EOF
chmod +x "$INSTALL_DIR/native/rulv_host.sh"
HOST_JSON="{\"name\":\"com.rulivevoice.launcher\",\"description\":\"RU Live Voice engine launcher\",\"path\":\"$INSTALL_DIR/native/rulv_host.sh\",\"type\":\"stdio\",\"allowed_origins\":[\"chrome-extension://lmikhbmcfkgdfnahliaahoakgfjghlhh/\"]}"
for d in "$HOME/Library/Application Support/Google/Chrome" "$HOME/Library/Application Support/Chromium" "$HOME/Library/Application Support/Yandex/YandexBrowser"; do
  mkdir -p "$d/NativeMessagingHosts"
  printf '%s\n' "$HOST_JSON" > "$d/NativeMessagingHosts/com.rulivevoice.launcher.json"
done
say '  автозапуск из браузера настроен'
if [ "${RULIVE_NO_SHORTCUTS:-0}" != "1" ] && [ -d "$HOME/Desktop" ]; then
  ln -sf "$INSTALL_DIR/start_backend.command" "$HOME/Desktop/RU Live Voice - запустить переводчик.command"
  ln -sf "$INSTALL_DIR/stop_backend.command" "$HOME/Desktop/RU Live Voice - остановить.command"
  say '  ярлыки на рабочем столе созданы'
fi

step '5/5. Браузер'
printf '%s' "$INSTALL_DIR/extension" | pbcopy 2>/dev/null || true
GUIDE="$INSTALL_DIR/enable_extension.html"
if [ -f "$ROOT/installer/enable_extension.html" ]; then
  python3 - "$ROOT/installer/enable_extension.html" "$GUIDE" "$INSTALL_DIR/extension" <<'PY' 2>/dev/null || sed "s#__EXT_PATH__#$INSTALL_DIR/extension#g" "$ROOT/installer/enable_extension.html" > "$GUIDE"
import sys; s=open(sys.argv[1],encoding='utf-8').read(); open(sys.argv[2],'w',encoding='utf-8').write(s.replace('__EXT_PATH__', sys.argv[3]))
PY
  [ "${RULIVE_NO_SHORTCUTS:-0}" != "1" ] && [ -d "$HOME/Desktop" ] && ln -sf "$GUIDE" "$HOME/Desktop/RU Live Voice - как включить расширение.html"
fi
if [ "${RULIVE_NO_OPEN:-0}" != "1" ]; then
  [ -d "/Applications/Google Chrome.app" ] && open -a "Google Chrome" "chrome://extensions/" 2>/dev/null || true
  [ -d "/Applications/Yandex.app" ] && open -a "Yandex" "browser://extensions/" 2>/dev/null || true
  [ -f "$GUIDE" ] && open "$GUIDE" 2>/dev/null || true
fi

say ''
say 'ГОТОВО: файлы установлены.'
say ''
say '#####  ОСТАЛСЯ 1 ШАГ: ВКЛЮЧИТЕ РАСШИРЕНИЕ В БРАУЗЕРЕ ВРУЧНУЮ  #####'
say "Пошаговая страница: $INSTALL_DIR/enable_extension.html"
say 'Один раз включите расширение в Chrome (chrome://extensions) или Яндекс Браузере (browser://extensions):'
say '  1. Включите «Режим разработчика».'
say '  2. «Загрузить распакованное расширение» → в окне выбора нажмите Cmd+Shift+G,'
say "     вставьте путь (он уже в буфере, Cmd+V): $INSTALL_DIR/extension → «Выбрать»."
say 'Дальше: откройте любой прямой эфир YouTube — переводчик запустится сам.'
say 'Запасной вариант: ярлык «RU Live Voice - запустить переводчик» на рабочем столе.'
