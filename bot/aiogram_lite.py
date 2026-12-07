"""Лёгкий импорт aiogram: модели Telegram собираются при первом использовании, а не все ~900 сразу.

`import aiogram` в конце `aiogram/types/__init__.py` вызывает `model_rebuild()` для КАЖДОГО типа Telegram
(подарки, истории, бизнес-аккаунты, Stars…). Pydantic при этом строит схемы проверки для всех — это около
100 МБ памяти и ~1.5 с процессора, а боту нужны десяток типов (сообщение, кнопка, нажатие, файл).
На бесплатном Render лимит 512 МБ и 0.1 процессора, поэтому:

  * install() на время импорта aiogram.types подменяет model_rebuild: вместо сборки схемы тип только запоминает
    словарь имён (тот самый `_types_namespace`, по которому разрешаются ссылки вида "Message");
  * при первом использовании типа pydantic сам достраивает его схему по этому словарю (так работает
    defer_build=True, который aiogram и так включает);
  * self_check() разбирает настоящий апдейт с сообщением и кнопкой. Не вышло — собираем всё как обычно.

Если aiogram уже импортирован или версия pydantic другая — ничего не трогаем. Отключить: AIOGRAM_FULL=1.
"""

from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)

_installed = False


def install() -> bool:
    """Импортировать aiogram.types «лениво». True — получилось, False — обычный импорт."""
    global _installed
    if _installed:
        return True
    if os.getenv("AIOGRAM_FULL", "").strip().lower() in ("1", "true", "yes") or "aiogram.types" in sys.modules:
        return False
    try:
        from pydantic import BaseModel
        orig = BaseModel.__dict__["model_rebuild"]
        orig_fn = orig.__func__
    except Exception as e:  # pragma: no cover - другая версия pydantic
        log.info("Лёгкий aiogram не включился: %s", e)
        return False

    def lazy(cls, *args, _types_namespace=None, force=False, **kwargs):
        if _types_namespace is not None and not force and not args and not cls.__pydantic_complete__:
            ns = dict(cls.__pydantic_parent_namespace__ or {})
            ns.update(_types_namespace)
            cls.__pydantic_parent_namespace__ = ns  # отсюда pydantic возьмёт имена при первой сборке
            mod = sys.modules.get(cls.__module__)
            if mod is not None:  # …и отсюда, когда тип собирается внутри другого (SendMessage → Message → User)
                g = mod.__dict__
                for k, v in _types_namespace.items():
                    g.setdefault(k, v)
            return None
        return orig_fn(cls, *args, _types_namespace=_types_namespace, force=force, **kwargs)

    meta_new = _defer_methods()
    BaseModel.model_rebuild = classmethod(lazy)
    try:
        import aiogram.types
        import aiogram.methods
        del aiogram  # нужен только сам импорт
    except Exception as e:  # pragma: no cover
        log.warning("Лёгкий aiogram: ошибка импорта (%s) — гружу обычный", e)
        BaseModel.model_rebuild = orig
        _undefer(meta_new)
        for k in [k for k in sys.modules if k == "aiogram" or k.startswith("aiogram.")]:
            del sys.modules[k]
        return False
    finally:
        BaseModel.model_rebuild = orig
        _undefer(meta_new)
    if not self_check():
        rebuild_all()
        return False
    _installed = True
    return True


def _defer_methods():
    """v54: методы API (SendMessage, AnswerCallbackQuery… — их ~170) aiogram собирает сразу при импорте, и каждый
    тянет за собой схемы всех связанных типов (Message → чат → пользователь → …) — это ещё ~60 МБ. На время импорта
    классы из aiogram.methods получают defer_build=True: схема метода строится при первом вызове (боту нужно ~10)."""
    try:
        from pydantic._internal._model_construction import ModelMetaclass
        orig = ModelMetaclass.__dict__["__new__"]
    except Exception as e:  # pragma: no cover - другая версия pydantic
        log.info("Лёгкие методы aiogram не включились: %s", e)
        return None

    def new(mcs, cls_name, bases, namespace, *args, **kwargs):
        if str(namespace.get("__module__", "")).startswith("aiogram.methods."):
            cfg = dict(namespace.get("model_config") or {})
            cfg["defer_build"] = True
            namespace["model_config"] = cfg
        return orig(mcs, cls_name, bases, namespace, *args, **kwargs)

    ModelMetaclass.__new__ = new
    return orig


def _undefer(orig) -> None:
    if orig is None:
        return
    from pydantic._internal._model_construction import ModelMetaclass
    ModelMetaclass.__new__ = orig


SAMPLE = {
    "update_id": 1,
    "message": {
        "message_id": 2, "date": 1700000000, "text": "/start",
        "chat": {"id": 1, "type": "private"}, "from": {"id": 1, "is_bot": False, "first_name": "A"},
        "reply_markup": {"inline_keyboard": [[{"text": "a", "callback_data": "b"}]]},
        "document": {"file_id": "x", "file_unique_id": "y", "file_name": "bot_state.json.gz"},
    },
}


def self_check() -> bool:
    """Модели достраиваются при первом использовании? Разбираем апдейт с сообщением, файлом и кнопкой."""
    try:
        from aiogram.methods import AnswerCallbackQuery, SendMessage
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Update
        u = Update.model_validate(SAMPLE)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="a", callback_data="b")]])
        m = SendMessage(chat_id=1, text="x", reply_markup=kb)
        return (u.message.text == "/start" and u.message.document.file_name == "bot_state.json.gz"
                and u.message.reply_markup.inline_keyboard[0][0].callback_data == "b"
                and m.reply_markup.inline_keyboard[0][0].callback_data == "b"
                and AnswerCallbackQuery(callback_query_id="1").callback_query_id == "1")
    except Exception as e:
        log.warning("Лёгкий aiogram: проверка не прошла (%s) — собираю все модели как обычно", e)
        return False


def rebuild_all() -> None:
    """Запасной путь: собрать схемы всех типов, как это делает обычный aiogram."""
    import aiogram.types as t
    ns = {name: getattr(t, name) for name in t.__all__}
    from typing import Literal, Optional, Union

    from aiogram.client.default import Default
    ns.update(List=list, Optional=Optional, Union=Union, Literal=Literal, Default=Default)
    for name in t.__all__:
        obj = getattr(t, name)
        if hasattr(obj, "model_rebuild"):
            try:
                obj.model_rebuild(force=True, _types_namespace=ns)
            except Exception:
                pass
