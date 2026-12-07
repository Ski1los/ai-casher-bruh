"""AI Casher. До любого импорта ccxt и aiogram включаем их лёгкие версии (бесплатный Render: 512 МБ, 0.1 процессора):
лёгкий ccxt — без ~110 ненужных бирж (−~50 МБ, bot/ccxt_lite.py), лёгкий aiogram — модели Telegram собираются при
первом использовании (−~90 МБ и −1.5 с на старте, bot/aiogram_lite.py)."""

from . import aiogram_lite as _aiogram_lite
from . import ccxt_lite as _ccxt_lite

_ccxt_lite.install()
_aiogram_lite.install()
