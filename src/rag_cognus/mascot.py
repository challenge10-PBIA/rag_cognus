"""Paleta fechada do mascote do perfil (specs 008 e 018). Fonte única: o front lê da API."""

from __future__ import annotations

import copy


def _opts(*rows: tuple[str, str, str | None]) -> list[dict]:
    return [{"id": i, "label": label, "hex": hex_} for i, label, hex_ in rows]


MASCOT_OPTIONS: dict[str, list[dict]] = {
    "figure": _opts(  # spec 018: primeira chave; reinterpreta o desenho, sem cor própria
        ("masculino", "Masculino", None),
        ("feminino", "Feminino", None),
    ),
    "skin": _opts(
        ("pele_1", "Clara", "#F6D5BF"),
        ("pele_2", "Clara média", "#EBBE97"),
        ("pele_3", "Média", "#D39A63"),
        ("pele_4", "Morena", "#B07647"),
        ("pele_5", "Morena escura", "#87553A"),
        ("pele_6", "Escura", "#5A3825"),
    ),
    "headwear": _opts(
        ("gorro", "Gorro de tricô", None),
        ("cabelo_curto", "Cabelo curto", None),
        ("cabelo_cacheado", "Cabelo cacheado", None),
        ("nenhum", "Sem cabelo", None),
    ),
    "headwear_color": _opts(
        ("petroleo", "Petróleo", "#0F4C5C"),
        ("lavanda", "Lavanda", "#7C78D6"),
        ("menta", "Menta", "#4FB38A"),
        ("coral", "Coral", "#E7735A"),
        ("mostarda", "Mostarda", "#E0A82E"),
        ("grafite", "Grafite", "#2E3338"),
        ("castanho", "Castanho", "#6B4226"),
        ("preto", "Preto", "#1B1B1B"),
        ("loiro", "Loiro", "#D8B25A"),
        ("ruivo", "Ruivo", "#B5532B"),
    ),
    "shirt": _opts(
        ("petroleo", "Petróleo", "#0F4C5C"),
        ("branca", "Branca", "#F7F5FA"),
        ("lavanda", "Lavanda", "#7C78D6"),
        ("menta", "Menta", "#4FB38A"),
        ("coral", "Coral", "#E7735A"),
        ("mostarda", "Mostarda", "#E0A82E"),
    ),
    # Spec 044: acessório (último campo); os itens vêm só dos baús da Chama da Voz.
    "accessory": _opts(("nenhum", "Nenhum", None)),
}

DEFAULT_MASCOT: dict = {
    "figure": "masculino",
    "skin": "pele_3",
    "headwear": "gorro",
    "headwear_color": "petroleo",
    "shirt": "menta",
    "accessory": "nenhum",
}

# Spec 038: cosméticos desbloqueados por nível (pele e figura nunca bloqueiam).
UNLOCKABLE: list[dict] = [
    {
        "slot": "headwear",
        "id": "headset",
        "label": "Headset de palestrante",
        "hex": None,
        "unlock_level": 2,
    },
    {"slot": "shirt", "id": "dourada", "label": "Dourada", "hex": "#D4A72C", "unlock_level": 3},
    {
        "slot": "headwear",
        "id": "chapeu_formatura",
        "label": "Chapéu de formatura",
        "hex": None,
        "unlock_level": 5,
    },
    {"slot": "shirt", "id": "vinho", "label": "Vinho", "hex": "#7A2E3A", "unlock_level": 6},
    {
        "slot": "headwear_color",
        "id": "dourado",
        "label": "Dourado",
        "hex": "#D4A72C",
        "unlock_level": 7,
    },
    {"slot": "shirt", "id": "galaxia", "label": "Galáxia", "hex": "#3B2A6B", "unlock_level": 8},
    {"slot": "headwear", "id": "coroa", "label": "Coroa", "hex": None, "unlock_level": 9},
]
# Spec 044 (D5): itens exclusivos dos baús da Chama da Voz (liberados ao abrir o baú).
_STREAK_ITEMS = (
    (7, "accessory", "cachecol_chamas", "Cachecol de chamas"),
    (14, "accessory", "broche_fogueira", "Broche de fogueira"),
    (30, "accessory", "aura_azul", "Aura azul"),
    (60, "headwear", "headset_fogo", "Headset de fogo"),
    (100, "headwear", "coroa_chamas", "Coroa de chamas"),
    (365, "headwear", "cabelo_fogo", "Cabelo de fogo"),
)
for _days, _slot, _id, _label in _STREAK_ITEMS:
    UNLOCKABLE.append(
        {
            "slot": _slot,
            "id": _id,
            "label": _label,
            "hex": None,
            "unlock_level": 0,
            "unlock_streak": _days,
        }
    )
_UNLOCK_AT = {(o["slot"], o["id"]): o["unlock_level"] for o in UNLOCKABLE}
_STREAK_AT = {
    (o["slot"], o["id"]): o["unlock_streak"] for o in UNLOCKABLE if o.get("unlock_streak")
}

IDS: dict[str, tuple[str, ...]] = {
    field: tuple(o["id"] for o in options)
    + tuple(o["id"] for o in UNLOCKABLE if o["slot"] == field)
    for field, options in MASCOT_OPTIONS.items()
}


def unlockables() -> list[dict]:
    return copy.deepcopy(UNLOCKABLE)


def streak_item(milestone: int) -> dict | None:
    """Item exclusivo do baú de `milestone` dias (spec 044), ou None."""
    item = next((o for o in UNLOCKABLE if o.get("unlock_streak") == milestone), None)
    return {k: item[k] for k in ("slot", "id", "label")} if item else None


def _is_locked(slot: str, item_id: str, level: int | None, opened) -> bool:
    if level is not None and _UNLOCK_AT.get((slot, item_id), 0) > level:
        return True
    needed = _STREAK_AT.get((slot, item_id))
    return bool(needed) and opened is not None and needed not in set(opened)


def locked_item(chosen: dict, level: int, opened=None) -> tuple[str, str, object] | None:
    """Primeiro item escolhido e bloqueado: (campo, id, nível necessário ou mensagem do baú)."""
    for field, value in (chosen or {}).items():
        needed = _UNLOCK_AT.get((field, value), 0)
        if needed > level:
            return field, value, needed
        streak = _STREAK_AT.get((field, value))
        if streak and streak not in set(opened or ()):
            return field, value, f"Abra o baú de {streak} dias."
    return None


def normalize(raw: object) -> dict:
    """Mascote completo: campo ausente, de tipo errado ou fora da paleta vira o padrão."""
    data = raw if isinstance(raw, dict) else {}
    return {
        field: value
        if isinstance(value := data.get(field), str) and value in IDS[field]
        else DEFAULT_MASCOT[field]
        for field in MASCOT_OPTIONS
    }


def options(level: int | None = None, opened=None) -> dict:
    """Corpo de `GET /v1/profile/mascot/options`; com `level`, marca o que está bloqueado.

    Spec 038: cada opção traz `unlock_level` (0 = livre) e `locked`; sem `level`, nada bloqueia.
    """
    palette = {}
    for field, base in MASCOT_OPTIONS.items():
        rows = [dict(o, unlock_level=0, unlock_streak=None) for o in base] + [
            {k: o.get(k) for k in ("id", "label", "hex", "unlock_level", "unlock_streak")}
            for o in UNLOCKABLE
            if o["slot"] == field
        ]
        palette[field] = [r | {"locked": _is_locked(field, r["id"], level, opened)} for r in rows]
    return {"options": palette, "default": dict(DEFAULT_MASCOT)}
