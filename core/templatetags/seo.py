"""{% capture nom %}...{% endcapture %} : rend son contenu une fois et le garde dans
une variable, sans rien afficher.

Sert a reutiliser le contenu des blocs title et description de base.html comme valeur
par defaut des balises de partage (og:*, twitter:*) : un bloc Django ne peut etre
affiche qu'une fois, et sans cela chaque page reprenait le titre de l'accueil.
"""
import re

from django import template
from django.utils.safestring import mark_safe

register = template.Library()


class CaptureNode(template.Node):
    def __init__(self, nodelist, varname):
        self.nodelist = nodelist
        self.varname = varname

    def render(self, context):
        text = re.sub(r"\s+", " ", self.nodelist.render(context)).strip()
        # Deja echappe par le rendu du contenu (autoescape) : ne pas l'echapper deux fois.
        context[self.varname] = mark_safe(text)
        return ""


@register.tag
def capture(parser, token):
    bits = token.split_contents()
    if len(bits) != 2:
        raise template.TemplateSyntaxError("Usage : {% capture nom %}...{% endcapture %}")
    nodelist = parser.parse(("endcapture",))
    parser.delete_first_token()
    return CaptureNode(nodelist, bits[1])
