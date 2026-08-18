"""Вызов Gemini (Nano Banana): системный промпт + референсы + целевое фото.

Ключ API у каждого пользователя свой — клиенты кэшируются по ключу.
"""
import io
from pathlib import Path

from PIL import Image
from google import genai
from google.genai import types

MAX_SIDE = 1024
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}

# Проверенная рабочая модель. Другие можно выбрать в меню бота —
# доступность конкретного имени модели зависит от ключа.
DEFAULT_MODEL = "gemini-2.5-flash-image"
KNOWN_MODELS = [
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-lite-image",
]

# $/1M токенов (вход, выход). Для моделей не из таблицы считаем по тарифу
# 2.5-flash-image — тогда это оценка, а не точная цена.
PRICES: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-image": (0.30, 30.0),
}
FALLBACK_PRICE = (0.30, 30.0)

_clients: dict[str, genai.Client] = {}


def _get_client(api_key: str) -> genai.Client:
    cli = _clients.get(api_key)
    if cli is None:
        cli = genai.Client(api_key=api_key)
        _clients[api_key] = cli
    return cli


def validate_key(api_key: str) -> str | None:
    """None — ключ рабочий, иначе текст ошибки. Синхронный (гонять в to_thread)."""
    try:
        next(iter(_get_client(api_key).models.list()), None)
        return None
    except Exception as e:
        _clients.pop(api_key, None)
        return str(e)


def _prep(src: bytes | Path) -> Image.Image:
    img = Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src)
    img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    return img


def cost_usd(model: str, in_tokens: int, out_tokens: int) -> float:
    p_in, p_out = PRICES.get(model, FALLBACK_PRICE)
    return in_tokens * p_in / 1e6 + out_tokens * p_out / 1e6


def edit_photo(org_dir: Path, target: bytes, system_prompt: str, user_text: str,
               model: str, api_key: str) -> tuple[bytes | None, dict]:
    """Синхронный вызов Gemini. Возвращает (байты картинки или None, usage)."""
    refs = sorted(p for p in (org_dir / "refs").glob("*") if p.suffix.lower() in IMG_EXT)

    header = system_prompt.strip() + "\n\n"
    if refs:
        header += (f"Ниже {len(refs)} референсных изображений (стиль/бренд/шаблон), "
                   f"затем — ЦЕЛЕВОЕ фото, которое нужно отредактировать.\n")
    header += f"Задача: {user_text or 'применить стандартную обработку по системному промпту'}"

    contents: list = [header]
    contents += [_prep(p) for p in refs]
    if refs:
        contents.append("--- ЦЕЛЕВОЕ ФОТО (редактировать именно его) ---")
    contents.append(_prep(target))

    resp = _get_client(api_key).models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
    )

    in_t = out_t = 0
    um = getattr(resp, "usage_metadata", None)
    if um is not None:
        in_t = um.prompt_token_count or 0
        out_t = um.candidates_token_count or 0
    usage = {"in_tokens": in_t, "out_tokens": out_t, "cost": cost_usd(model, in_t, out_t)}

    if resp.candidates:
        for part in resp.candidates[0].content.parts or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data, usage
    return None, usage
