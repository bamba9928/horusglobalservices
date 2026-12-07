"""Icones SVG inline et nettoyage des emojis.

{% load icons %}
{% icon "zap" "w-6 h-6" %}             icone Lucide (trait), decorative (aria-hidden)
{% icon "python" "w-8 h-8" %}          logo Simple Icons (plein)
{% icon "lock-keyhole" "w-5 h-5" label="Securite" %}   icone porteuse de sens (role=img)

{{ article.content|sans_emoji|safe }}  retire les emojis d'un contenu saisi dans l'admin
"""
import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from core.icons import BRANDS, LUCIDE

register = template.Library()

# Epaisseur de trait un peu plus fine que celle de Lucide (2) : rendu plus net et moderne.
STROKE_WIDTH = "1.75"


@register.simple_tag
def icon(name, css="w-6 h-6", label=""):
    if name in LUCIDE:
        paint = (
            f'fill="none" stroke="currentColor" stroke-width="{STROKE_WIDTH}" '
            'stroke-linecap="round" stroke-linejoin="round"'
        )
        body = LUCIDE[name]
    elif name in BRANDS:
        paint = 'fill="currentColor"'
        body = f'<path d="{BRANDS[name][1]}"/>'
    else:
        raise template.TemplateSyntaxError(f"Icone inconnue : {name!r} (voir core/icons.py)")

    a11y = f'role="img" aria-label="{escape(label)}"' if label else 'aria-hidden="true" focusable="false"'
    return mark_safe(
        f'<svg class="{escape(css)}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f"{paint} {a11y}>{body}</svg>"
    )


# Pictogrammes emoji avec leurs modificateurs (selecteur de variante, teinte de peau, sequences
# ZWJ) et l'espace qui les suit : « ⚠️ Attention » devient « Attention ». Les symboles
# typographiques (→ • — ▲ ©) sont hors de ces plages ; ✓ et ✔ sont gardes expressement.
_PICTO = "\U0001F000-\U0001FAFF☀-➿⭐⭕⬛⬜⌚⌛⏩-⏳⏸-⏺"
EMOJI_RE = re.compile(
    f"[{_PICTO}](?<![✓✔])"
    "[︎️\U0001F3FB-\U0001F3FF]*"
    f"(?:‍[{_PICTO}][︎️\U0001F3FB-\U0001F3FF]*)*"
    "[  ]?"
)


@register.filter(is_safe=True)
def sans_emoji(value):
    if not value:
        return value
    return EMOJI_RE.sub("", str(value))
