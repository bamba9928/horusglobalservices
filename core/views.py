import html
import logging

from django.contrib.staticfiles import finders
from django.http import HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.template.loader import render_to_string
from django.contrib import messages
from django.core.mail import send_mail
from django.conf import settings
from django.core.paginator import Paginator
from django.utils.html import strip_tags
from django.utils.text import Truncator

from django.db import models
from .models import LegalPage, Article, Project
from .forms import ContactForm, get_client_ip


# Configuration du logger
logger = logging.getLogger(__name__)

AUDIT_REQUEST_TYPE = "audit"
AUDIT_PREFILL_MESSAGE = (
    "Bonjour, je souhaiterais obtenir un audit complet "
    "(performance, SQL, sécurité) pour mon projet."
)


# Carrousel "Projets recents" de l'accueil
MARQUEE_MIN_CARDS = 6          # cartes minimum par moitie de piste (> largeur ecran)
MARQUEE_SECONDS_PER_CARD = 7   # vitesse constante quel que soit le nombre de projets


def _for_log(value):
    """Neutralise les retours à la ligne d'une valeur fournie par le visiteur
    (en-tête, champ de formulaire) avant de la journaliser : sans cela, une
    valeur forgée pourrait inventer de fausses lignes dans les logs."""
    return str(value).replace("\r", "\\r").replace("\n", "\\n")


def home(request):
    """Page d'accueil optimisée"""
    # On limite les requêtes SQL pour accélérer le FCP
    recent_articles = Article.objects.filter(is_published=True).order_by("-created_at")[:3]
    # Carrousel defilant : on prend tous les projets mis en avant.
    featured_projects = list(Project.objects.filter(is_featured=True).order_by("-id"))

    # La boucle CSS (translateX -50%) n'est continue que si chaque moitie de la
    # piste est plus large que le conteneur : on repete donc la liste jusqu'a
    # avoir au moins MARQUEE_MIN_CARDS cartes par moitie.
    marquee_repeat = range(-(-MARQUEE_MIN_CARDS // len(featured_projects))) if featured_projects else range(0)
    cards_per_half = len(featured_projects) * len(marquee_repeat)

    return render(request, "core/home.html", {
        "recent_articles": recent_articles,
        "featured_projects": featured_projects,
        "marquee_repeat": marquee_repeat,
        "marquee_duration": cards_per_half * MARQUEE_SECONDS_PER_CARD,
    })


def services(request):
    return render(request, "core/services.html")


# Photo de la page « À propos ». Tant que le fichier n'est pas déposé dans
# static/img/, la page affiche le logo à la place (pas d'image cassée).
ABOUT_PHOTO = "img/bamba-dieng.webp"


def about(request):
    photo = ABOUT_PHOTO if finders.find(ABOUT_PHOTO) else None
    return render(request, "core/about.html", {"about_photo": photo})


def skills(request):
    return render(request, "core/skills.html")


def blog(request):
    """Liste des articles avec pagination"""
    articles_list = Article.objects.filter(is_published=True).order_by("-created_at")
    paginator = Paginator(articles_list, 9)
    page_number = request.GET.get("page")
    articles = paginator.get_page(page_number)
    return render(request, "core/blog.html", {"articles": articles})


def search(request):
    """Recherche sur les articles et projets"""
    query = request.GET.get("q", "").strip()
    articles = []
    projects = []

    if query:
        articles = Article.objects.filter(
            is_published=True
        ).filter(
            models.Q(title__icontains=query)
            | models.Q(summary__icontains=query)
            | models.Q(content__icontains=query)
        ).order_by("-created_at")[:20]

        projects = Project.objects.filter(
            models.Q(title__icontains=query)
            | models.Q(description__icontains=query)
            | models.Q(technologies__icontains=query)
        ).order_by("-id")[:20]

    return render(request, "core/search.html", {
        "query": query,
        "articles": articles,
        "projects": projects,
    })


def article_detail(request, slug):
    article = get_object_or_404(Article, slug=slug, is_published=True)
    return render(request, "core/article_detail.html", {"article": article})


def contact(request):
    """Gestion du formulaire de contact et demande d'audit"""
    request_type = request.GET.get("type") or request.POST.get("request_type")
    is_audit_request = request_type == AUDIT_REQUEST_TYPE

    initial_data = {}
    if is_audit_request:
        initial_data["message"] = AUDIT_PREFILL_MESSAGE

    if request.method == "POST":
        # ✅ IMPORTANT : on passe request au formulaire (honeypot / logs / anti-spam)
        form = ContactForm(request.POST, request=request)

        if form.is_valid():
            contact_obj = form.save()

            # Préparation de l'email
            subject = f"Nouveau contact de {contact_obj.name} - Horus Global"
            if is_audit_request:
                subject = f"🚨 DEMANDE D'AUDIT - {contact_obj.name}"

            client_ip = get_client_ip(request)
            user_agent = request.META.get("HTTP_USER_AGENT", "N/A")

            message = f"""
Nouveau message reçu depuis le site :

Type : {'Audit' if is_audit_request else 'Contact standard'}
Nom : {contact_obj.name}
Email : {contact_obj.email}
Téléphone : {contact_obj.phone}
IP : {client_ip}
User-Agent : {user_agent}

Message :
{contact_obj.message}
""".strip()

            recipient_email = getattr(settings, "PUBLIC_EMAIL", None)
            from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None)

            if recipient_email and from_email:
                try:
                    send_mail(
                        subject,
                        message,
                        from_email,
                        [recipient_email],
                    )
                except Exception as e:
                    logger.error(
                        "Erreur envoi email contact | email=%s ip=%s err=%s",
                        _for_log(contact_obj.email),
                        _for_log(client_ip),
                        e,
                        exc_info=True,
                    )
            else:
                logger.warning(
                    "Email non envoyé : DEFAULT_FROM_EMAIL ou PUBLIC_EMAIL manquant "
                    "| from=%s to=%s",
                    from_email,
                    recipient_email,
                )

            logger.info(
                "Contact enregistré | type=%s name=%s email=%s ip=%s",
                "audit" if is_audit_request else "standard",
                _for_log(contact_obj.name),
                _for_log(contact_obj.email),
                _for_log(client_ip),
            )

            messages.success(
                request,
                f"Merci {contact_obj.name} ! Votre demande a bien été envoyée."
            )

            # ✅ conserve le contexte audit après redirection
            if is_audit_request:
                # URL résolue côté serveur, jamais reconstruite depuis la requête
                return redirect(f"{reverse('contact')}?type={AUDIT_REQUEST_TYPE}")
            return redirect("contact")

        # ✅ Log utile si validation échoue (anti-spam / erreurs)
        logger.warning(
            "Contact form invalide | ip=%s ua=%s errors=%s",
            _for_log(get_client_ip(request)),
            _for_log(request.META.get("HTTP_USER_AGENT", "N/A")),
            form.errors.as_json(),
        )

    else:
        # ✅ IMPORTANT : on passe aussi request au GET
        form = ContactForm(initial=initial_data, request=request)

    return render(request, "core/contact.html", {
        "form": form,
        "request_type": request_type,
        "is_audit_request": is_audit_request,
    })


def portfolio(request):
    """Page Portfolio avec pagination et correction order_by"""
    projects_list = Project.objects.all().order_by("-id")

    # Pagination : 9 projets par page
    paginator = Paginator(projects_list, 9)
    page_number = request.GET.get("page")
    projects = paginator.get_page(page_number)

    return render(request, "core/portfolio.html", {"projects": projects})


def project_detail(request, slug):
    project = get_object_or_404(Project, slug=slug)
    return render(request, "core/project_detail.html", {"project": project})


def legal_page_detail(request, slug):
    page = get_object_or_404(LegalPage, slug=slug)
    return render(request, "core/legal.html", {"page": page})


def custom_bad_request_view(request, exception):
    """Vue 404 personnalisée"""
    return render(request, "404.html", status=404)


def robots_txt(request):
    content = render_to_string("robots.txt", {
        "domain": request.get_host(),
        "scheme": "https" if request.is_secure() else "http",
    })
    return HttpResponse(content, content_type="text/plain")


def _one_line(text, limit):
    """Texte brut sur une ligne (sans balises ni entites HTML), coupe a `limit` caracteres."""
    plain = html.unescape(strip_tags(text or ""))
    return Truncator(" ".join(plain.split())).chars(limit)


def llms_txt(request):
    """/llms.txt : presentation du site pour les assistants IA (format llmstxt.org).

    Resume en Markdown des pages, realisations et articles, avec leurs adresses de
    reference : un assistant (ChatGPT, Claude, Perplexity...) y trouve en une requete
    ce que fait Horus Global Services, sans parcourir le HTML. Genere depuis la base :
    un article ou un projet publie y apparait sans autre intervention.
    """
    site = settings.SITE_URL
    context = {
        "SITE_URL": site,
        "articles": [
            (a.title, site + a.get_absolute_url(), _one_line(a.summary, 200))
            for a in Article.objects.filter(is_published=True).order_by("-created_at")
        ],
        "projects": [
            (p.title, site + p.get_absolute_url(), _one_line(p.description, 200))
            for p in Project.objects.all().order_by("-id")
        ],
        "legal_pages": [
            (page.get_title_display(), site + reverse("legal_page", args=[page.slug]))
            for page in LegalPage.objects.order_by("id")
        ],
    }
    content = render_to_string("llms.txt", context)
    return HttpResponse(content, content_type="text/plain; charset=utf-8")
