#!/bin/sh
# Wispbyte запускает этот файл перед каждым стартом (если он есть в репозитории).
# Бесплатный сервер — 1 ГБ диска: чистим кэш pip и недокачанные файлы, чтобы установка не падала
# с «No space left on device». Ошибки здесь не должны мешать запуску бота.
rm -rf "$HOME/.cache/pip" /tmp/pip-* "$HOME"/.local/lib/python*/site-packages/imageio_ffmpeg* 2>/dev/null
exit 0
