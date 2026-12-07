import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from django import forms
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.cache import cache

from .models import Contact

logger = logging.getLogger(__name__)

# Jeton de formulaire : heure d'affichage signée par le serveur (infalsifiable), posée
# dans le champ caché par JavaScript uniquement (voir templates/core/contact.html).
# Un robot qui poste sans exécuter de JS, ou trop vite, ou avec un vieux jeton, est refusé.
FORM_TOKEN_SALT = "core.contact.form-token"
FORM_MIN_SECONDS = 3  # moins que ça : un humain n'a pas pu remplir le formulaire
FORM_MAX_AGE = 6 * 3600  # au-delà, la page a expiré (le formulaire réaffiché en donne un neuf)

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
# Codes d'erreur dus à NOTRE configuration (clé secrète absente ou fausse), pas au visiteur
TURNSTILE_CONFIG_ERRORS = {"missing-input-secret", "invalid-input-secret"}


def make_form_token(started_at=None):
    """Jeton signé contenant l'heure (secondes epoch) d'affichage du formulaire."""
    return signing.dumps({"t": time.time() if started_at is None else started_at}, salt=FORM_TOKEN_SALT)


def turnstile_enabled():
    return bool(settings.TURNSTILE_SITE_KEY and settings.TURNSTILE_SECRET_KEY)


def verify_turnstile(token, remote_ip=""):
    """Vérifie un jeton Cloudflare Turnstile auprès de Cloudflare.

    Renvoie True / False ; None si la vérification n'a pas pu se faire : Cloudflare
    injoignable ou en erreur 5xx, ou clé secrète refusée (erreur de configuration).
    Le formulaire passe alors, les autres filtres restant actifs : un visiteur ne
    peut provoquer aucun de ces cas, et on ne perd pas un vrai client.

    Cloudflare répond en HTTP 400 à certains refus : une 400 avec un corps JSON est
    une vraie réponse (souvent un refus), surtout pas une panne.
    """
    payload = {"secret": settings.TURNSTILE_SECRET_KEY, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip
    data = urllib.parse.urlencode(payload).encode()
    try:
        with urllib.request.urlopen(TURNSTILE_VERIFY_URL, data=data, timeout=5) as resp:
            result = json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            result = json.load(exc)
        except ValueError:
            result = None
        if exc.code >= 500 or not isinstance(result, dict):
            logger.error("Turnstile en erreur HTTP %s, formulaire accepté sans captcha", exc.code)
            return None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.error("Turnstile injoignable, formulaire accepté sans captcha : %s", exc)
        return None
    codes = set(result.get("error-codes") or [])
    if codes & TURNSTILE_CONFIG_ERRORS:
        logger.error(
            "Clé secrète Turnstile refusée par Cloudflare (%s) : corriger TURNSTILE_SECRET_KEY "
            "dans .env. Formulaire accepté sans captcha en attendant.",
            sorted(codes),
        )
        return None
    if not result.get("success"):
        logger.info("Turnstile refusé : %s", result.get("error-codes"))
    return bool(result.get("success"))


# Blacklist simple (tu peux déplacer en settings.py plus tard)
BLOCKED_EMAILS = {
    "zekisuquc419@gmail.com",
}

BLOCKED_DOMAINS = {
    # Domaines jetables / temporaires
    "tempmail.com",
    "10minutemail.com",
    "mailinator.com",
    "guerrillamail.com",
    "throwaway.email",
    "yopmail.com",
    "trashmail.com",
    "dispostable.com",
    "maildrop.cc",
    "sharklasers.com",
    "guerrillamailblock.com",
    "grr.la",
    "tempail.com",
    "temp-mail.org",
    "fakeinbox.com",
    "mohmal.com",
    "getnada.com",
    "emailondeck.com",
    "33mail.com",
    "mailnesia.com",
    "mintemail.com",
    "tempr.email",
    "discard.email",
    "mailcatch.com",
    "harakirimail.com",
}

# Rate limiting : max de soumissions par IP
RATE_LIMIT_MAX = 5  # max 5 soumissions
RATE_LIMIT_WINDOW = 3600  # par heure (en secondes)


def get_client_ip(request):
    """IP du visiteur, telle que nginx la transmet dans X-Real-IP.

    nginx ne la tire de CF-Connecting-IP que pour les connexions venant de
    Cloudflare (/etc/nginx/conf.d/cloudflare-realip.conf sur le serveur) : une
    connexion directe garde sa vraie adresse. Jamais X-Forwarded-For : sa
    première valeur est choisie librement par le visiteur.
    """
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


class ContactForm(forms.ModelForm):
    """Formulaire de contact stylisé avec Tailwind CSS + anti-spam"""

    # Honeypot (champ caché)
    website = forms.CharField(required=False)

    # Jeton signé (heure d'affichage), rempli par JavaScript : voir make_form_token
    form_started_at = forms.CharField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = Contact
        fields = ["name", "email", "phone", "message"]  # on garde seulement les champs du modèle
        widgets = {
            "name": forms.TextInput(attrs={
                "placeholder": "Jean Dupont",
                "autocomplete": "name",
                "class": "w-full bg-white/5 border border-white/10 rounded-xl px-4 py-3 text-white placeholder-gray-500 focus:outline-none focus:border-white focus:ring-1 focus:ring-white transition-all"
            }),
            "email": forms.EmailInput(attrs={
                "placeholder": "jean@example.com",
                "autocomplete": "email",
                "class": "w-full bg-white/5 border border-white/10 rounded-xl px-4 py-3 text-white placeholder-gray-500 focus:outline-none focus:border-white focus:ring-1 focus:ring-white transition-all"
            }),
            "phone": forms.TextInput(attrs={
                "placeholder": "+221 77 123 45 67",
                "autocomplete": "tel",
                "class": "w-full bg-white/5 border border-white/10 rounded-xl px-4 py-3 text-white placeholder-gray-500 focus:outline-none focus:border-white focus:ring-1 focus:ring-white transition-all"
            }),
            "message": forms.Textarea(attrs={
                "placeholder": "Décrivez votre projet : type d'application, fonctionnalités souhaitées, délais...",
                "rows": 5,
                "class": "w-full bg-white/5 border border-white/10 rounded-xl px-4 py-3 text-white placeholder-gray-500 focus:outline-none focus:border-white focus:ring-1 focus:ring-white transition-all resize-none"
            }),
        }

    def __init__(self, *args, **kwargs):
        """
        Tu peux passer request si tu veux (utile pour logs / IP plus tard) :
        form = ContactForm(request.POST or None, request=request)
        """
        self.request = kwargs.pop("request", None)
        super().__init__(*args, **kwargs)

        # Honeypot rendu invisible sans casser le backend
        self.fields["website"].widget = forms.TextInput(attrs={
            "tabindex": "-1",
            "autocomplete": "off",
            "style": "position:absolute;left:-9999px;opacity:0;height:0;width:0;",
            "aria-hidden": "true",
        })

        # Jeton neuf à chaque affichage (y compris après une erreur de saisie)
        self.form_token = make_form_token()
        self.turnstile_site_key = settings.TURNSTILE_SITE_KEY if turnstile_enabled() else ""

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if len(name) < 2:
            raise forms.ValidationError("Le nom doit contenir au moins 2 caractères.")

        # Rejeter les noms contenant des chiffres ou caractères suspects
        if re.search(r"\d", name):
            raise forms.ValidationError("Le nom ne doit pas contenir de chiffres.")

        # Rejeter les noms avec trop de caractères spéciaux (spam typique)
        special_count = len(re.findall(r"[^a-zA-ZÀ-ÿ\s\-']", name))
        if special_count > 1:
            raise forms.ValidationError("Le nom contient des caractères non autorisés.")

        return name

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()

        # Blocage email exact
        if email in BLOCKED_EMAILS:
            raise ValidationError("Adresse email non autorisée.")

        # Blocage domaine
        if "@" in email:
            domain = email.split("@")[-1]
            if domain in BLOCKED_DOMAINS:
                raise ValidationError("Domaine email non autorisé.")

            # Rejeter les emails avec trop de chiffres (souvent générés par bots)
            local_part = email.split("@")[0]
            digit_count = sum(1 for c in local_part if c.isdigit())
            if len(local_part) > 3 and digit_count > len(local_part) * 0.6:
                raise ValidationError("Adresse email non autorisée.")

        return email

    def clean_message(self):
        message = (self.cleaned_data.get("message") or "").strip()
        if len(message) < 10:
            raise forms.ValidationError("Le message est un peu court (min. 10 caractères).")

        # Heuristiques anti-spam
        lower_msg = message.lower()

        spam_keywords = [
            "crypto", "bitcoin", "ethereum", "nft", "blockchain",
            "casino", "poker", "betting", "gambling",
            "loan", "forex", "trading", "investment opportunity",
            "seo service", "seo optimization", "backlink",
            "whatsapp", "telegram",
            "viagra", "cialis", "pharmacy", "diet pill",
            "click here", "buy now", "free money", "earn money",
            "make money online", "work from home", "passive income",
            "nigerian prince", "lottery winner",
            "cheap followers", "buy followers", "instagram followers",
            # Prospection automatisée ("reply YES", "unsubscribe")
            "unsubscribe", "reply yes", "reply with yes", "free trial",
            # Contenu adulte
            "onlyfans", "porn", "nudes",
        ]
        if any(keyword in lower_msg for keyword in spam_keywords):
            raise forms.ValidationError("Message détecté comme spam.")

        # Balises HTML / BBCode : un visiteur n'en écrit pas, les robots à liens si.
        # Pas d'espace après "<" (comme en HTML) : "a < b et c > d" reste permis. Aucun
        # quantificateur ambigu (temps linéaire, pas de ReDoS sur "<" + milliers d'espaces).
        if re.search(r"</?[a-z][a-z0-9]*(?:\s[^<>]*)?>|\[/?(?:url|link|img)\b|href\s*=", lower_msg):
            raise forms.ValidationError("Le message ne doit pas contenir de code HTML.")

        # Trop de liens => suspect
        links_count = len(re.findall(r"https?://|www\.", lower_msg))
        if links_count >= 2:
            raise forms.ValidationError("Trop de liens dans le message.")

        # Détection de caractères répétitifs (ex: "aaaaaa", "!!!!!!")
        if re.search(r"(.)\1{5,}", message):
            raise forms.ValidationError("Message détecté comme spam.")

        # Trop de majuscules (cri / spam)
        alpha_chars = [c for c in message if c.isalpha()]
        if len(alpha_chars) > 20:
            upper_ratio = sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars)
            if upper_ratio > 0.7:
                raise forms.ValidationError("Évitez d'écrire en majuscules.")

        return message

    def clean_phone(self):
        phone = (self.cleaned_data.get("phone") or "").strip()
        if not phone:
            return ""

        # Validation précise de la chaîne entière
        if not re.fullmatch(r"\+?[\d\s\-]{7,20}", phone):
            raise forms.ValidationError("Numéro de téléphone invalide.")

        # Numéro bidon des robots (ex. +79990000000) : 6 chiffres identiques d'affilée
        if re.search(r"(\d)\1{5,}", re.sub(r"\D", "", phone)):
            raise forms.ValidationError("Numéro de téléphone invalide.")
        return phone

    def clean_website(self):
        """Honeypot : si rempli, très probable bot."""
        value = (self.cleaned_data.get("website") or "").strip()
        if value:
            raise ValidationError("Spam détecté.")
        return value

    def clean(self):
        cleaned_data = super().clean()

        # Rate limiting par IP
        if self.request:
            ip = get_client_ip(self.request)
            cache_key = f"contact_rate_{ip}"
            submissions = cache.get(cache_key, 0)
            if submissions >= RATE_LIMIT_MAX:
                raise ValidationError(
                    "Trop de soumissions. Veuillez réessayer plus tard."
                )
            cache.set(cache_key, submissions + 1, RATE_LIMIT_WINDOW)

        # Jeton signé : obligatoire (avant, un robot qui ne l'envoyait pas passait)
        token = (cleaned_data.get("form_started_at") or "").strip()
        try:
            elapsed = time.time() - float(signing.loads(token, salt=FORM_TOKEN_SALT)["t"])
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            raise ValidationError(
                "Envoi refusé : activez JavaScript, rechargez la page puis réessayez."
            )
        if elapsed > FORM_MAX_AGE:
            raise ValidationError("La page a expiré : renvoyez le formulaire.")
        if elapsed < FORM_MIN_SECONDS:
            raise ValidationError("Soumission trop rapide. Veuillez réessayer.")

        # Cloudflare Turnstile (si les clés sont configurées), en dernier : un appel
        # réseau seulement pour un envoi qui a passé tous les autres filtres
        if turnstile_enabled() and not self.errors:
            captcha = (self.data.get("cf-turnstile-response") or "").strip()
            ip = get_client_ip(self.request) if self.request else ""
            if not captcha or verify_turnstile(captcha, ip) is False:
                raise ValidationError("Vérification anti-robot échouée. Veuillez réessayer.")

        return cleaned_data