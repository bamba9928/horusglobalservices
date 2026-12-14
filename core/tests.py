from pathlib import Path
from unittest.mock import patch

import importlib
import json
import re
import shutil
import sys
import tempfile
import time
from html.parser import HTMLParser
from io import BytesIO, StringIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.template.loader import get_template
from django.core import mail
from django.core.management import CommandError, call_command
from django.core.cache import cache
from django.core.mail.backends.smtp import EmailBackend as SmtpEmailBackend
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.templatetags.static import static
from django.urls import clear_url_caches, reverse
from django.views.defaults import server_error

from PIL import Image

from django_ckeditor_5.fields import CKEditor5Field

from config.mailers import build_mailers

from .article_cleanup import clean_article_html
from .forms import ContactForm, make_form_token
from .models import Article, Contact, LegalPage, Project
from .views import MARQUEE_MIN_CARDS

TEMPLATES_DIR = Path(settings.BASE_DIR) / "templates"

# Le formulaire de contact limite chaque IP a 5 envois par heure via le cache. Avec le
# FileBasedCache de la config, ce compteur survivait entre deux executions des tests
# (le 6e passage de la journee echouait) : cache en memoire, vide a chaque test.
TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
LOCMEM_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def _form_token(age=10):
    """Jeton de formulaire tel que la page l'aurait donné il y a `age` secondes."""
    return make_form_token(time.time() - age)


def _template_files():
    return sorted(
        p for p in TEMPLATES_DIR.rglob("*") if p.suffix in {".html", ".txt"}
    )


class ContactFormTests(TestCase):
    def test_contact_form_strips_name_message_and_phone(self):
        form = ContactForm(
            data={
                "name": "  Alice Ndiaye  ",
                "email": "alice@example.com",
                "form_started_at": _form_token(),
                "phone": "  +221 77 123 45 67  ",
                "message": "  Besoin d'un audit sécurité complet.  ",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["name"], "Alice Ndiaye")
        self.assertEqual(form.cleaned_data["phone"], "+221 77 123 45 67")
        self.assertEqual(
            form.cleaned_data["message"], "Besoin d'un audit sécurité complet."
        )

    def test_contact_form_rejects_invalid_phone(self):
        form = ContactForm(
            data={
                "name": "Alice Ndiaye",
                "email": "alice@example.com",
                "form_started_at": _form_token(),
                "phone": "invalid-phone",
                "message": "Besoin d'un audit sécurité complet.",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("phone", form.errors)


@override_settings(CACHES=LOCMEM_CACHE)
class ContactViewTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch("core.views.send_mail")
    def test_contact_view_audit_type_is_preserved_on_post(self, send_mail_mock):
        response = self.client.post(
            reverse("contact"),
            data={
                "request_type": "audit",
                "name": "Alice Ndiaye",
                "email": "alice@example.com",
                "form_started_at": _form_token(),
                "phone": "+221771234567",
                "message": "Bonjour, je souhaite un audit applicatif complet.",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contact.objects.count(), 1)
        self.assertEqual(response.redirect_chain, [(f"{reverse('contact')}?type=audit", 302)])

        send_mail_mock.assert_called_once()
        args, _ = send_mail_mock.call_args
        self.assertIn("DEMANDE D'AUDIT", args[0])
        self.assertIn("Type : Audit", args[1])

    @patch("core.views.send_mail")
    def test_contact_view_logs_cannot_be_forged_with_line_breaks(self, send_mail_mock):
        # En-têtes et nom venus de la requête : un retour à la ligne y
        # fabriquerait une fausse ligne de log s'il était écrit tel quel.
        forged = {
            "HTTP_X_REAL_IP": "203.0.113.7\nINFO faux evenement",
            "HTTP_USER_AGENT": "Mozilla\r\nERROR faux evenement",
        }
        valid = {
            "name": "Alice\nNdiaye",
            "email": "alice@example.com",
            "form_started_at": _form_token(),
            "phone": "+221771234567",
            "message": "Bonjour, je souhaite un audit applicatif complet.",
        }
        invalid = {**valid, "phone": "invalid-phone"}

        with self.assertLogs("core.views", level="INFO") as logs:
            self.client.post(reverse("contact"), data=valid, **forged)
            self.client.post(reverse("contact"), data=invalid, **forged)

        self.assertEqual(len(logs.records), 2)
        for record in logs.records:
            line = record.getMessage()
            self.assertNotIn("\n", line)
            self.assertNotIn("\r", line)
            self.assertIn("203.0.113.7\\nINFO faux evenement", line)
        self.assertIn("name=Alice\\nNdiaye", logs.records[0].getMessage())
        self.assertIn("ua=Mozilla\\r\\nERROR faux evenement", logs.records[1].getMessage())

    @patch("core.views.send_mail")
    def test_contact_rate_limit_ignores_forged_x_forwarded_for(self, send_mail_mock):
        # Changer X-Forwarded-For à chaque envoi ne doit pas remettre le compteur
        # à zéro : seule l'IP transmise par nginx (X-Real-IP) compte.
        data = {
            "name": "Alice Ndiaye",
            "email": "alice@example.com",
            "form_started_at": _form_token(),
            "phone": "+221771234567",
            "message": "Bonjour, je souhaite un audit applicatif complet.",
        }
        for i in range(6):
            self.client.post(
                reverse("contact"),
                data=data,
                HTTP_X_FORWARDED_FOR=f"198.51.100.{i}",
                HTTP_X_REAL_IP="203.0.113.7",
            )

        self.assertEqual(Contact.objects.count(), 5)

    def test_contact_view_prefills_audit_message_on_get(self):
        response = self.client.get(reverse("contact"), {"type": "audit"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mode audit prioritaire activé")
        self.assertContains(response, "audit complet")


@override_settings(CACHES=LOCMEM_CACHE, TURNSTILE_SITE_KEY="", TURNSTILE_SECRET_KEY="")
class ContactAntiSpamTests(TestCase):
    """Spams réellement reçus en novembre-décembre 2026 (admin, Messages de contact)."""

    VALID = {
        "name": "Alice Ndiaye",
        "email": "alice@example.com",
        "phone": "+221771234567",
        "message": "Bonjour, je souhaite un devis pour une application mobile.",
    }

    def setUp(self):
        cache.clear()

    def _form(self, **overrides):
        data = {**self.VALID, "form_started_at": _form_token(), **overrides}
        return ContactForm(data=data)

    def test_real_spam_samples_are_rejected(self):
        samples = {
            "lien HTML": {"message": "<a href=https://exemple.test/>VIDEO FOR SALE</a>"},
            "balises": {"message": "<b>Pleasure paradise</b> - <b>Grab your discounts now!</b>"},
            "BBCode": {"message": "Great site [url=https://exemple.test]click[/url] thanks"},
            "reply YES": {"message": "Want a free audit of your site? Reply YES and I'll send details."},
            "unsubscribe": {"message": "Need engineers 24/7? If not, reply unsubscribe to opt out."},
            "téléphone bidon": {"phone": "+79990000000"},
        }
        for label, overrides in samples.items():
            with self.subTest(label):
                self.assertFalse(self._form(**overrides).is_valid())

    def test_ordinary_requests_still_pass(self):
        for message in (
            "Mon site actuel est https://exemple.sn, je veux une refonte en < 2 mois.",
            "Bonjour, budget 3 > 2 millions ? Merci de me rappeler au +221 77 000 12 34.",
            "Il faut que le délai a < b et que le coût c > d, merci <3",
        ):
            with self.subTest(message):
                form = self._form(message=message)
                self.assertTrue(form.is_valid(), form.errors)

    def test_html_filter_is_not_vulnerable_to_redos(self):
        # Alerte CodeQL : l'ancienne regex prenait ~3 s sur "<" + 20 000 espaces
        for message in ("<" + " " * 50000 + "x", "<a" + " " * 50000, "</" * 25000):
            with self.subTest(message[:3]):
                started = time.perf_counter()
                self._form(message=message).is_valid()
                self.assertLess(time.perf_counter() - started, 1)

    def test_form_token_is_required_signed_and_not_too_fresh(self):
        cases = {
            "absent (robot sans JavaScript)": "",
            "ancien format falsifiable": str(time.time() - 60),
            "signature forgée": _form_token()[:-3] + "abc",
            "envoyé en 1 seconde": _form_token(age=1),
            "page vieille de 7 heures": _form_token(age=7 * 3600),
        }
        for label, token in cases.items():
            with self.subTest(label):
                form = self._form(form_started_at=token)
                self.assertFalse(form.is_valid())
                self.assertTrue(form.non_field_errors())

    def test_page_hands_out_the_token_for_javascript_only(self):
        html = self.client.get(reverse("contact")).content.decode()

        self.assertIn('<input type="hidden" name="form_started_at" value="">', html)
        token = re.search(r'data-form-token="([^"]+)"', html).group(1)
        self.assertIn("form.dataset.formToken", html)

        real_time = time.time
        with patch("core.forms.time.time", lambda: real_time() + 10), patch("core.views.send_mail"):
            self.client.post(reverse("contact"), {**self.VALID, "form_started_at": token})
        self.assertEqual(Contact.objects.count(), 1)

    def test_turnstile_is_off_without_keys(self):
        html = self.client.get(reverse("contact")).content.decode()
        self.assertNotIn("cf-turnstile", html)
        self.assertNotIn("challenges.cloudflare.com", html)
        self.assertTrue(self._form().is_valid())


@override_settings(CACHES=LOCMEM_CACHE, TURNSTILE_SITE_KEY="site-key", TURNSTILE_SECRET_KEY="secret")
class ContactTurnstileTests(TestCase):
    def setUp(self):
        cache.clear()

    def _post(self, **extra):
        data = {**ContactAntiSpamTests.VALID, "form_started_at": _form_token(), **extra}
        with patch("core.views.send_mail"):
            return self.client.post(reverse("contact"), data, HTTP_X_REAL_IP="203.0.113.7")

    def test_widget_and_script_are_rendered(self):
        html = self.client.get(reverse("contact")).content.decode()
        self.assertIn('class="cf-turnstile" data-sitekey="site-key"', html)
        self.assertIn("https://challenges.cloudflare.com/turnstile/v0/api.js", html)

    def test_missing_or_refused_captcha_is_rejected(self):
        self._post()
        with patch("core.forms.verify_turnstile", return_value=False):
            self._post(**{"cf-turnstile-response": "jeton-refuse"})
        self.assertEqual(Contact.objects.count(), 0)

    def test_valid_captcha_is_accepted_with_visitor_ip(self):
        with patch("core.forms.verify_turnstile", return_value=True) as verify:
            self._post(**{"cf-turnstile-response": "jeton-ok"})
        verify.assert_called_once_with("jeton-ok", "203.0.113.7")
        self.assertEqual(Contact.objects.count(), 1)

    def test_cloudflare_outage_does_not_lose_real_clients(self):
        with patch("core.forms.verify_turnstile", return_value=None):
            self._post(**{"cf-turnstile-response": "jeton"})
        self.assertEqual(Contact.objects.count(), 1)

    def test_verify_turnstile_reads_cloudflare_answer(self):
        from urllib.error import URLError

        from .forms import verify_turnstile

        def answer(body):
            response = BytesIO(json.dumps(body).encode())
            return patch("core.forms.urllib.request.urlopen", return_value=response)

        with answer({"success": True}) as urlopen:
            self.assertIs(verify_turnstile("tok", "203.0.113.7"), True)
        sent = urlopen.call_args.kwargs["data"].decode()
        self.assertIn("secret=secret", sent)
        self.assertIn("response=tok", sent)
        self.assertIn("remoteip=203.0.113.7", sent)

        with answer({"success": False, "error-codes": ["invalid-input-response"]}):
            self.assertIs(verify_turnstile("tok"), False)

        with patch("core.forms.urllib.request.urlopen", side_effect=URLError("down")):
            self.assertIsNone(verify_turnstile("tok"))

    def test_http_400_is_an_answer_not_an_outage(self):
        # Constaté en prod le 2026-12-07 : Cloudflare répond HTTP 400 + JSON à un refus.
        # HTTPError hérite de URLError : traitée comme une panne, elle laissait tout passer.
        from urllib.error import HTTPError

        from .forms import verify_turnstile

        def http_error(code, body):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            error = HTTPError(TURNSTILE_URL, code, "erreur", {}, BytesIO(raw))
            return patch("core.forms.urllib.request.urlopen", side_effect=error)

        with http_error(400, {"success": False, "error-codes": ["invalid-input-response"]}):
            self.assertIs(verify_turnstile("jeton-forge"), False)
        with http_error(400, {"success": False, "error-codes": ["timeout-or-duplicate"]}):
            self.assertIs(verify_turnstile("jeton-rejoue"), False)

        # Clé secrète fausse : notre erreur de configuration, pas celle du visiteur
        with http_error(400, {"success": False, "error-codes": ["invalid-input-secret"]}), \
                self.assertLogs("core.forms", level="ERROR") as logs:
            self.assertIsNone(verify_turnstile("tok"))
        self.assertIn("TURNSTILE_SECRET_KEY", logs.output[0])

        # Vraie panne côté Cloudflare
        with http_error(502, b"<html>Bad gateway</html>"):
            self.assertIsNone(verify_turnstile("tok"))

    def test_forged_captcha_is_rejected_when_cloudflare_answers_400(self):
        from urllib.error import HTTPError

        body = json.dumps({"success": False, "error-codes": ["invalid-input-response"]}).encode()
        error = HTTPError(TURNSTILE_URL, 400, "Bad Request", {}, BytesIO(body))
        with patch("core.forms.urllib.request.urlopen", side_effect=error):
            self._post(**{"cf-turnstile-response": "jeton-forge"})
        self.assertEqual(Contact.objects.count(), 0)


class TemplateSanityTests(SimpleTestCase):
    def test_no_multiline_django_comments(self):
        """{# ... #} doit tenir sur UNE ligne : Django n'interprete pas un
        commentaire multi-ligne, qui s'affiche alors en clair sur le site.
        Pour plusieurs lignes, utiliser {% comment %} ... {% endcomment %}."""
        offenders = []
        for path in _template_files():
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), start=1):
                start = line.find("{#")
                while start != -1:
                    end = line.find("#}", start + 2)
                    if end == -1:
                        offenders.append(f"{path.relative_to(TEMPLATES_DIR)}:{number}")
                        break
                    start = line.find("{#", end + 2)

        self.assertEqual(
            offenders,
            [],
            "Commentaire {# #} multi-ligne (affiche en clair) : utiliser "
            "{% comment %}...{% endcomment %}",
        )

    def test_all_templates_compile(self):
        for path in _template_files():
            get_template(path.relative_to(TEMPLATES_DIR).as_posix())


class HomeCarouselTests(TestCase):
    def _create_projects(self, count):
        for i in range(count):
            Project.objects.create(
                title=f"Projet {i}",
                slug=f"projet-{i}",
                description="Description du projet. " * 5,
                image=f"portfolio/projet-{i}.webp",
                technologies="Django, Tailwind",
                is_featured=True,
            )

    def test_home_renders_carousel_without_leaking_template_syntax(self):
        self._create_projects(2)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="project-marquee__track"')
        self.assertNotContains(response, "{#")
        self.assertNotContains(response, "{%")

    def test_only_first_copy_is_exposed_to_screen_readers(self):
        self._create_projects(2)

        html = self.client.get(reverse("home")).content.decode()

        self.assertEqual(html.count('aria-label="Voir le projet'), 2)

    def test_carousel_repeats_projects_to_fill_the_loop(self):
        self._create_projects(1)

        html = self.client.get(reverse("home")).content.decode()

        # 2 moities identiques, chacune d'au moins MARQUEE_MIN_CARDS cartes
        self.assertEqual(
            html.count('class="project-marquee__item'), 2 * MARQUEE_MIN_CARDS
        )

    def test_home_without_featured_projects_has_no_carousel(self):
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'class="project-marquee__track"')


def _make_article(slug="mon-article", published=True, **extra):
    return Article.objects.create(
        title=extra.pop("title", f"Article {slug}"),
        slug=slug,
        summary=extra.pop("summary", "Résumé de l'article."),
        content=extra.pop("content", "<p>Contenu de l'article.</p>"),
        is_published=published,
        **extra,
    )


def _make_project(slug="mon-projet", **extra):
    return Project.objects.create(
        title=extra.pop("title", f"Projet {slug}"),
        slug=slug,
        description=extra.pop("description", "Description du projet."),
        image=f"portfolio/{slug}.webp",
        technologies=extra.pop("technologies", "Django, Tailwind"),
        **extra,
    )


class PublicPagesTests(TestCase):
    def test_main_pages_return_200(self):
        for name in ("home", "about", "services", "skills", "portfolio", "blog", "contact", "search"):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_skills_page_lists_backend_and_frontend_stack(self):
        html = self.client.get(reverse("skills")).content.decode()

        for tech in ("Rust", "Go", "TypeScript", "React", "Next.js", "Astro"):
            with self.subTest(tech=tech):
                self.assertIn(f">{tech}<", html)

    def test_home_exposes_skip_link_and_main_target(self):
        html = self.client.get(reverse("home")).content.decode()

        self.assertIn('href="#main-content"', html)
        self.assertIn('id="main-content"', html)

    def test_home_json_ld_search_action_targets_the_search_page(self):
        html = self.client.get(reverse("home")).content.decode()

        self.assertIn(reverse("search") + "?q={search_term_string}", html)
        self.assertNotIn("/blog/?q=", html)

    def test_seo_defaults_match_the_current_positioning(self):
        html = self.client.get(reverse("home")).content.decode()

        self.assertIn("l'assurance et les PME", html)
        self.assertNotIn("infaillible", html)

    def test_about_page_presents_the_person_and_is_linked(self):
        html = self.client.get(reverse("about")).content.decode()

        self.assertIn("Bamba Dieng", html)
        self.assertIn('"@type": "Person"', html)
        self.assertIn('href="%s"' % reverse("about"), self.client.get(reverse("home")).content.decode())

    def test_about_page_falls_back_to_logo_without_photo(self):
        with patch("core.views.ABOUT_PHOTO", "img/absente.webp"):
            html = self.client.get(reverse("about")).content.decode()

        self.assertNotIn("absente.webp", html)
        self.assertIn("horus-logo-mark-256", html)


class BlogTests(TestCase):
    def test_blog_lists_only_published_articles(self):
        _make_article("publie", title="Article publié")
        _make_article("brouillon", published=False, title="Article brouillon")

        response = self.client.get(reverse("blog"))

        self.assertContains(response, "Article publié")
        self.assertNotContains(response, "Article brouillon")

    def test_article_detail_ok_and_unpublished_is_404(self):
        _make_article("publie", title="Article publié")
        _make_article("brouillon", published=False)

        ok = self.client.get(reverse("article_detail", args=["publie"]))
        hidden = self.client.get(reverse("article_detail", args=["brouillon"]))

        self.assertEqual(ok.status_code, 200)
        self.assertContains(ok, "Article publié")
        self.assertEqual(hidden.status_code, 404)


class PortfolioTests(TestCase):
    def test_portfolio_and_project_detail(self):
        _make_project("alpha", title="Projet Alpha")

        listing = self.client.get(reverse("portfolio"))
        detail = self.client.get(reverse("project_detail", args=["alpha"]))
        missing = self.client.get(reverse("project_detail", args=["inconnu"]))

        self.assertContains(listing, "Projet Alpha")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(missing.status_code, 404)


class SearchTests(TestCase):
    def test_search_finds_articles_and_projects(self):
        _make_article("django-perf", title="Optimiser Django", summary="Requêtes SQL")
        _make_article("brouillon", published=False, title="Django secret")
        _make_project("shop", title="Boutique", technologies="Django, Redis")

        response = self.client.get(reverse("search"), {"q": "Django"})

        self.assertContains(response, "Optimiser Django")
        self.assertContains(response, "Boutique")
        self.assertNotContains(response, "Django secret")

    def test_search_without_query_returns_empty_page(self):
        response = self.client.get(reverse("search"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["articles"]), [])
        self.assertEqual(list(response.context["projects"]), [])


class SeoEndpointsTests(TestCase):
    def test_sitemap_lists_content_but_not_drafts(self):
        _make_article("publie")
        _make_article("brouillon", published=False)
        _make_project("alpha")

        response = self.client.get("/sitemap.xml")

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("/blog/publie/", body)
        self.assertIn("/portfolio/alpha/", body)
        self.assertNotIn("/blog/brouillon/", body)

    def test_robots_txt_points_to_sitemap_and_hides_admin(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"].split(";")[0], "text/plain")
        body = response.content.decode()
        self.assertIn("Sitemap: https://horuservices.cloud/sitemap.xml", body)
        self.assertIn("Disallow: /admin-horus/", body)
        self.assertIn("Disallow: /ckeditor5/", body)

    def test_rss_feed_lists_published_articles_only(self):
        _make_article("publie", title="Article publié")
        _make_article("brouillon", published=False, title="Article brouillon")

        response = self.client.get(reverse("article_feed"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Article publié")
        self.assertNotContains(response, "Article brouillon")


def _meta(html, attr, name):
    """Valeur content d'une balise <meta attr="name" content="...">."""
    match = re.search(r'<meta %s="%s" content="([^"]*)"' % (attr, re.escape(name)), html)
    return match.group(1) if match else None


def _json_ld(html):
    return [
        json.loads(block)
        for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    ]


SITE = "https://horuservices.cloud"


@override_settings(
    SITE_URL=SITE,
    ALLOWED_HOSTS=["testserver", "horuservices.cloud", "www.horuservices.cloud"],
)
class SeoMetadataTests(TestCase):
    def test_www_redirects_permanently_to_the_main_domain(self):
        response = self.client.get("/services/?utm_source=x", HTTP_HOST="www.horuservices.cloud")

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], SITE + "/services/?utm_source=x")

    def test_main_domain_is_served_without_redirect(self):
        response = self.client.get("/services/", HTTP_HOST="horuservices.cloud")

        self.assertEqual(response.status_code, 200)

    def test_canonical_and_og_url_ignore_host_and_tracking_parameters(self):
        html = self.client.get("/services/?utm_source=x&fbclid=y").content.decode()

        self.assertIn('<link rel="canonical" href="%s/services/">' % SITE, html)
        self.assertEqual(_meta(html, "property", "og:url"), SITE + "/services/")
        self.assertNotIn("testserver", html.split("</head>")[0])

    def test_canonical_keeps_only_real_pagination(self):
        from .context_processors import seo

        factory = RequestFactory()
        cases = {"2": "/blog/?page=2", "1": "/blog/", "abc": "/blog/", "": "/blog/"}
        for page, expected in cases.items():
            with self.subTest(page=page):
                request = factory.get("/blog/", {"page": page, "utm_source": "x"})
                self.assertEqual(seo(request)["canonical_url"], SITE + expected)

    def test_share_tags_default_to_the_page_title_and_description(self):
        """Avant : services, portfolio, contact... partageaient le titre de l'accueil."""
        for name in ("services", "skills", "portfolio", "blog", "contact"):
            with self.subTest(page=name):
                html = self.client.get(reverse(name)).content.decode()
                title = re.search(r"<title>(.*?)</title>", html, re.S).group(1)
                description = _meta(html, "name", "description")

                self.assertTrue(title and description)
                self.assertEqual(_meta(html, "property", "og:title"), title)
                self.assertEqual(_meta(html, "name", "twitter:title"), title)
                self.assertEqual(_meta(html, "property", "og:description"), description)
                self.assertEqual(_meta(html, "name", "twitter:description"), description)

    def test_project_description_is_plain_text_on_one_line(self):
        _make_project(
            "assur",
            title="Gestion assurance",
            # Une ligne vide terminerait le resume (premier paragraphe) : sauts simples ici.
            description="<h2>Gestion assurance auto</h2>\n<p>Devis, clients et\n  véhicules.</p>" + " mot" * 80,
        )

        html = self.client.get(reverse("project_detail", args=["assur"])).content.decode()
        description = _meta(html, "name", "description")

        self.assertTrue(description.startswith("Gestion assurance auto Devis, clients et véhicules."))
        self.assertNotIn("<", description)
        self.assertNotIn("\n", description)
        self.assertLessEqual(len(description), 160)
        self.assertEqual(_meta(html, "property", "og:title"), "Gestion assurance — Réalisation | Horus Global")

    def test_project_summary_stops_at_the_first_paragraph(self):
        """Le resume ne deborde plus sur le paragraphe suivant (fins de ligne de l'admin : CRLF)."""
        _make_project(
            "immo",
            title="Immo",
            description="Plateforme immobilière au Sénégal.\r\n\r\nL'espace propriétaire suit les paiements.",
        )

        html = self.client.get(reverse("project_detail", args=["immo"])).content.decode()
        llms = self.client.get("/llms.txt").content.decode()

        self.assertEqual(_meta(html, "name", "description"), "Plateforme immobilière au Sénégal.")
        self.assertIn("/portfolio/immo/): Plateforme immobilière au Sénégal.\n", llms)
        self.assertIn("suit les paiements", html)  # la page affiche toujours la description entiere

    def test_project_lead_without_blank_line_is_the_whole_description(self):
        project = Project(description="  Une seule ligne.\nSuite sans ligne vide.  ")

        self.assertEqual(project.lead, "Une seule ligne.\nSuite sans ligne vide.")

    def test_article_author_is_the_person_of_the_about_page(self):
        _make_article("publie", title="L'article publié")

        article = _json_ld(self.client.get(reverse("article_detail", args=["publie"])).content.decode())
        about = _json_ld(self.client.get(reverse("about")).content.decode())

        posting = next(item for item in article if item["@type"] == "BlogPosting")
        person = next(item for item in about if item["@type"] == "Person")
        self.assertEqual(posting["headline"], "L'article publié")
        self.assertEqual(posting["author"]["@type"], "Person")
        self.assertEqual(posting["author"]["@id"], person["@id"])
        self.assertEqual(posting["mainEntityOfPage"]["@id"], SITE + "/blog/publie/")
        self.assertEqual(posting["publisher"]["@id"], SITE + "/#organization")
        for field in ("datePublished", "dateModified"):
            self.assertRegex(posting[field], r"[+-]\d\d:\d\d$")  # ISO 8601 complet

    def test_structured_data_is_valid_json_with_fixed_urls(self):
        _make_article("publie")
        for url in (reverse("home"), reverse("about"), reverse("article_detail", args=["publie"])):
            with self.subTest(url=url):
                blocks = _json_ld(self.client.get(url).content.decode())
                self.assertTrue(blocks)
                self.assertNotIn("testserver", json.dumps(blocks))

        organization = _json_ld(self.client.get(reverse("home")).content.decode())[0]
        self.assertEqual(organization["@id"], SITE + "/#organization")
        self.assertIn(settings.X_URL, organization["sameAs"])

    def test_twitter_account_matches_the_x_profile(self):
        html = self.client.get(reverse("home")).content.decode()

        handle = _meta(html, "name", "twitter:site")
        self.assertEqual(handle, "@" + settings.X_URL.rstrip("/").rsplit("/", 1)[1])

    def test_search_results_and_404_are_not_indexed(self):
        home = self.client.get(reverse("home")).content.decode()
        search = self.client.get(reverse("search"), {"q": "django"}).content.decode()
        missing = self.client.get("/cette-page-n-existe-pas/").content.decode()

        self.assertEqual(_meta(home, "name", "robots"), "index, follow")
        self.assertEqual(_meta(search, "name", "robots"), "noindex, follow")
        self.assertEqual(_meta(missing, "name", "robots"), "noindex")


@override_settings(SITE_URL=SITE)
class LlmsTxtTests(TestCase):
    def test_llms_txt_summarises_the_site_for_ai_assistants(self):
        _make_article("publie", title="L'article publié", summary="<p>Résumé\n\nsur deux lignes</p>")
        _make_article("brouillon", published=False, title="Article brouillon")
        _make_project("alpha", title="Projet Alpha", description="Plateforme <b>Django</b> & Wave")
        LegalPage.objects.create(title="cookies", slug="cookies", content="<p>Cookies</p>")

        response = self.client.get("/llms.txt")
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertTrue(body.startswith("# Horus Global Services\n"))
        self.assertIn("- [L'article publié](%s/blog/publie/): Résumé sur deux lignes\n" % SITE, body)
        self.assertIn("- [Projet Alpha](%s/portfolio/alpha/): Plateforme Django & Wave\n" % SITE, body)
        self.assertIn("- [Politique des Cookies](%s/legal/cookies/)" % SITE, body)
        self.assertNotIn("Article brouillon", body)
        self.assertNotIn("&#x27;", body)
        self.assertNotIn("&amp;", body)


class ErrorPagesTests(TestCase):
    def test_custom_404_page(self):
        response = self.client.get("/cette-page-n-existe-pas/")

        self.assertContains(response, "Page introuvable", status_code=404)

    def test_500_page_is_standalone(self):
        """Rendue sans contexte : elle ne doit dependre ni de base.html ni de {% url %}."""
        response = server_error(RequestFactory().get("/"))

        self.assertEqual(response.status_code, 500)
        body = response.content.decode()
        self.assertIn("Erreur 500", body)
        self.assertIn('href="/contact/"', body)
        self.assertNotIn("{%", body)


class AdminSmokeTests(TestCase):
    """Garde-fou pour les montees de version (Django, django-unfold...)."""

    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            email="admin@example.com",
            password="mot-de-passe-de-test",
            first_name="Admin",
            last_name="Test",
        )
        _make_article("publie")
        _make_project("alpha")
        Contact.objects.create(name="Alice", email="alice@example.com", message="Bonjour")

    def test_admin_index_and_changelists_render(self):
        self.client.force_login(self.admin_user)

        urls = [reverse("admin:index")] + [
            reverse(f"admin:core_{model}_changelist")
            for model in ("article", "project", "contact", "customuser")
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_admin_add_and_change_forms_render(self):
        self.client.force_login(self.admin_user)
        contact = Contact.objects.get()
        urls = [
            reverse("admin:core_article_add"), reverse("admin:core_project_add"),
            reverse("admin:core_legalpage_add"), reverse("admin:core_customuser_add"),
            reverse("admin:core_contact_change", args=[contact.pk]),
            reverse("admin:core_project_change", args=[Project.objects.get().pk]),
            reverse("admin:core_customuser_change", args=[self.admin_user.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_contact_admin_actions_update_the_flags(self):
        self.client.force_login(self.admin_user)
        contact = Contact.objects.get()
        url = reverse("admin:core_contact_changelist")

        for action, field in (("mark_as_read", "is_read"), ("mark_as_responded", "is_responded")):
            with self.subTest(action=action):
                response = self.client.post(url, {"action": action, "_selected_action": [contact.pk]})
                self.assertEqual(response.status_code, 302)
                contact.refresh_from_db()
                self.assertTrue(getattr(contact, field))

    def test_admin_requires_login(self):
        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])


class LoggingConfigTests(SimpleTestCase):
    def test_disallowed_host_noise_is_silenced(self):
        logger = settings.LOGGING["loggers"]["django.security.DisallowedHost"]

        self.assertEqual(logger["handlers"], ["null"])
        self.assertFalse(logger["propagate"])

    def test_error_log_is_rotated(self):
        handler = settings.LOGGING["handlers"]["file"]

        self.assertTrue(handler["class"].endswith("RotatingFileHandler"))
        self.assertGreater(handler["backupCount"], 0)

    def test_unknown_host_is_rejected_with_400(self):
        response = self.client.get("/", HTTP_HOST="evil.example.org")

        self.assertEqual(response.status_code, 400)


class SelfHostedFontsTests(TestCase):
    """Les polices sont servies par le site : aucune requete vers Google Fonts."""

    def setUp(self):
        self.html = self.client.get(reverse("home")).content.decode()

    def test_no_request_to_google_fonts(self):
        self.assertNotIn("fonts.googleapis.com", self.html)
        self.assertNotIn("fonts.gstatic.com", self.html)

    def test_critical_latin_subsets_are_preloaded(self):
        for name in ("inter-latin-wght-normal", "plus-jakarta-sans-latin-wght-normal"):
            with self.subTest(font=name):
                self.assertRegex(
                    self.html,
                    rf'<link rel="preload" href="[^"]*{name}\.woff2" as="font" type="font/woff2" crossorigin>',
                )

    def test_every_declared_font_file_exists(self):
        urls = re.findall(r'url\("([^"]+\.woff2)"\)', self.html)

        self.assertGreaterEqual(len(urls), 4)  # 2 familles x (latin + latin-ext)
        for url in urls:
            with self.subTest(url=url):
                relative = url.removeprefix(settings.STATIC_URL)
                self.assertIsNotNone(finders.find(relative), f"fichier de police introuvable : {url}")

    def test_font_families_match_the_tailwind_theme(self):
        # input.css : --font-display / --font-body doivent pointer sur ces @font-face
        for family in ("Plus Jakarta Sans", "Inter"):
            with self.subTest(family=family):
                self.assertIn(f'font-family: "{family}"', self.html)


def _png_upload(name="photo.png", content_type="image/png"):
    buffer = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, "PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


class CKEditor5Tests(TestCase):
    """CKEditor 5 remplace CKEditor 4 (fin de vie) : champs, admin, envoi d'images."""

    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.staff = user_model.objects.create_superuser(
            email="staff@example.com", password="mot-de-passe-de-test", first_name="S", last_name="T"
        )
        cls.visitor = user_model.objects.create_user(
            email="visiteur@example.com", password="mot-de-passe-de-test"
        )

    def test_rich_text_fields_use_ckeditor5(self):
        for model in (Article, LegalPage):
            with self.subTest(model=model.__name__):
                self.assertIsInstance(model._meta.get_field("content"), CKEditor5Field)

    def test_ckeditor4_is_not_installed_anymore(self):
        self.assertNotIn("ckeditor", settings.INSTALLED_APPS)
        self.assertNotIn("ckeditor_uploader", settings.INSTALLED_APPS)
        self.assertIn("django_ckeditor_5", settings.INSTALLED_APPS)

    def test_heading_options_keep_h1_to_h3_used_by_existing_articles(self):
        views = {o["view"] for o in settings.CKEDITOR_5_CONFIGS["default"]["heading"]["options"] if "view" in o}

        self.assertLessEqual({"h1", "h2", "h3"}, views)

    def test_admin_forms_load_the_editor(self):
        article = _make_article("existant")
        self.client.force_login(self.staff)

        for url in (
            reverse("admin:core_article_add"),
            reverse("admin:core_article_change", args=[article.pk]),
            reverse("admin:core_legalpage_add"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "django_ckeditor_5/dist/bundle.js")
                self.assertContains(response, 'class="django_ckeditor_5"')
                self.assertContains(response, "django_ckeditor_5/dist/translations/fr.js")
                self.assertContains(response, settings.CKEDITOR_5_CUSTOM_CSS)

    def test_dark_theme_stylesheet_exists_and_themes_the_content_text(self):
        path = finders.find(settings.CKEDITOR_5_CUSTOM_CSS)

        self.assertIsNotNone(path, "feuille de style du theme sombre introuvable")
        css = Path(path).read_text(encoding="utf-8")
        # --ck-content-font-color vaut #000 par defaut : sans cette surcharge, texte noir sur fond sombre
        self.assertIn("html.dark", css)
        self.assertIn("--ck-content-font-color", css)

    def test_legal_pages_can_now_be_managed_from_the_admin(self):
        self.client.force_login(self.staff)

        self.assertEqual(self.client.get(reverse("admin:core_legalpage_changelist")).status_code, 200)

    def test_saving_an_article_from_the_admin_keeps_the_html(self):
        self.client.force_login(self.staff)
        html = '<h2>Titre</h2><p style="text-align:center;">Bonjour <strong>monde</strong></p>'

        response = self.client.post(
            reverse("admin:core_article_add"),
            {"title": "Nouvel article", "slug": "nouvel-article", "summary": "Resume", "category": "news",
             "content": html, "created_at_0": "2026-10-03", "created_at_1": "10:00:00", "is_published": "on"},
        )

        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["adminform"].form.errors)
        self.assertEqual(Article.objects.get(slug="nouvel-article").content, html)

    def test_upload_is_refused_to_visitors_and_anonymous_users(self):
        url = reverse("ck_editor_5_upload_file")
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            anonymous = self.client.post(url, {"upload": _png_upload()})
            self.client.force_login(self.visitor)
            visitor = self.client.post(url, {"upload": _png_upload()})

        self.assertEqual(anonymous.status_code, 403)
        self.assertEqual(visitor.status_code, 403)

    def test_staff_can_upload_an_image_into_dated_uploads_folder(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            response = self.client.post(reverse("ck_editor_5_upload_file"), {"upload": _png_upload()})
            self.assertEqual(response.status_code, 200)
            url = response.json()["url"]
            self.assertRegex(url, r"^/media/uploads/\d{4}/\d{2}/photo[\w]*\.png$")
            saved = Path(media) / url.removeprefix("/media/")
            self.assertTrue(saved.is_file())
            Image.open(saved).verify()

    def test_upload_rejects_non_image_extension_and_fake_images(self):
        self.client.force_login(self.staff)
        url = reverse("ck_editor_5_upload_file")
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            wrong_type = self.client.post(url, {"upload": SimpleUploadedFile("notes.txt", b"hello")})
            fake_png = self.client.post(url, {"upload": SimpleUploadedFile("faux.png", b"<script>alert(1)</script>")})
            svg = self.client.post(url, {"upload": SimpleUploadedFile("logo.svg", b"<svg onload=alert(1)/>")})
            leftovers = [p for p in Path(media).rglob("*") if p.is_file()]

        for response in (wrong_type, fake_png, svg):
            self.assertEqual(response.status_code, 400)
        self.assertEqual(leftovers, [])

    def test_upload_path_traversal_is_neutralized(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            response = self.client.post(
                reverse("ck_editor_5_upload_file"), {"upload": _png_upload("../../evil.png")}
            )
            self.assertEqual(response.status_code, 200)
            url = response.json()["url"]
            self.assertNotIn("..", url)
            self.assertTrue((Path(media) / url.removeprefix("/media/")).resolve().is_relative_to(Path(media).resolve()))

    def test_public_article_renders_ckeditor5_markup(self):
        content = (
            '<figure class="image image-style-align-left"><img src="/media/uploads/2026/10/a.png" alt="Schema">'
            "<figcaption>Légende</figcaption></figure>"
            '<pre><code class="language-python">print("ok")</code></pre>'
            '<figure class="table"><table><tbody><tr><td>A</td><td>B</td></tr></tbody></table></figure>'
        )
        _make_article("riche", content=content)

        html = self.client.get(reverse("article_detail", args=["riche"])).content.decode()

        for fragment in ('class="image image-style-align-left"', 'class="language-python"', '<figure class="table">', "Légende"):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, html)


class MailersConfigTests(SimpleTestCase):
    """Django 6.1 : MAILERS remplace EMAIL_HOST & co (depreciés). Memes variables d'environnement."""

    PROD_ENV = {
        "EMAIL_HOST": "smtp.example.org", "EMAIL_PORT": "465", "EMAIL_USE_TLS": "False",
        "EMAIL_HOST_USER": "robot", "EMAIL_HOST_PASSWORD": "secret", "EMAIL_TIMEOUT": "7",
    }

    def test_debug_prints_emails_to_the_console(self):
        mailers = build_mailers(True, {})

        self.assertEqual(mailers["default"]["BACKEND"], "django.core.mail.backends.console.EmailBackend")

    def test_production_reads_the_same_environment_variables_as_before(self):
        mailer = build_mailers(False, self.PROD_ENV)["default"]

        self.assertEqual(mailer["BACKEND"], "django.core.mail.backends.smtp.EmailBackend")
        self.assertEqual(
            mailer["OPTIONS"],
            {"host": "smtp.example.org", "port": 465, "use_tls": False,
             "username": "robot", "password": "secret", "timeout": 7},
        )

    def test_defaults_are_those_of_the_previous_settings(self):
        options = build_mailers(False, {})["default"]["OPTIONS"]

        self.assertEqual(
            options,
            {"host": "smtp.sendgrid.net", "port": 587, "use_tls": True,
             "username": "", "password": "", "timeout": 20},
        )

    def test_options_are_accepted_by_the_smtp_backend(self):
        # Meme chemin que send_mail() : mail.mailers[alias] (instancier le backend a la main
        # est deprecie en 6.1). Aucune connexion n'est ouverte tant qu'on n'envoie rien.
        with override_settings(MAILERS=build_mailers(False, self.PROD_ENV)):
            backend = mail.mailers["default"]

        self.assertIsInstance(backend, SmtpEmailBackend)
        self.assertEqual((backend.host, backend.port, backend.username, backend.use_tls, backend.timeout),
                         ("smtp.example.org", 465, "robot", False, 7))

    def test_project_settings_define_mailers_and_no_deprecated_email_settings(self):
        self.assertTrue(hasattr(__import__("config.settings", fromlist=["MAILERS"]), "MAILERS"))
        raw = Path(settings.BASE_DIR, "config", "settings.py").read_text(encoding="utf-8")
        for name in ("EMAIL_BACKEND", "EMAIL_HOST ", "EMAIL_PORT", "EMAIL_USE_TLS", "EMAIL_HOST_USER",
                     "EMAIL_HOST_PASSWORD", "EMAIL_TIMEOUT"):
            with self.subTest(setting=name):
                self.assertNotRegex(raw, rf"^{name}\s*=", "reglage deprecie reapparu")


@override_settings(CACHES=LOCMEM_CACHE)
class ContactMailDeliveryTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_contact_form_sends_the_notification_through_the_mailers(self):
        response = self.client.post(
            reverse("contact"),
            {"name": "Alice Ndiaye", "email": "alice@example.com", "phone": "+221771234567",
             "message": "Bonjour, je souhaite un devis pour une application.",
             "form_started_at": _form_token()},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertIn("Alice Ndiaye", message.subject)
        self.assertEqual(message.to, [settings.PUBLIC_EMAIL])
        self.assertEqual(message.from_email, settings.DEFAULT_FROM_EMAIL)


class _InlineCodeScanner(HTMLParser):
    """Releve les <script>/<style> en ligne (hors JSON-LD) et les attributs on*= d'une page."""

    def __init__(self):
        super().__init__()
        self.script_nonces, self.style_nonces, self.handlers = [], [], []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        self.handlers += [(tag, name) for name in attributes if name.startswith("on")]
        if tag == "script" and "src" not in attributes and attributes.get("type") != "application/ld+json":
            self.script_nonces.append(attributes.get("nonce"))
        if tag == "style":
            self.style_nonces.append(attributes.get("nonce"))


def _directives(policy):
    return {part.split()[0]: part.split()[1:] for part in policy.split(";") if part.strip()}


class ContentSecurityPolicyTests(TestCase):
    """CSP stricte a nonce sur le site public (core/middleware.py)."""

    @classmethod
    def setUpTestData(cls):
        _make_article("a")
        _make_project("p")
        LegalPage.objects.create(title="mentions-legales", slug="mentions-legales", content="<p>Mentions</p>")

    def public_urls(self):
        return [
            reverse("home"), reverse("services"), reverse("skills"), reverse("portfolio"), reverse("blog"),
            reverse("contact"), reverse("search") + "?q=django", reverse("article_detail", args=["a"]),
            reverse("project_detail", args=["p"]), reverse("legal_page", args=["mentions-legales"]),
            "/page-introuvable/",
        ]

    def test_public_pages_send_a_strict_nonce_based_policy(self):
        for url in self.public_urls():
            with self.subTest(url=url):
                policy = _directives(self.client.get(url)["Content-Security-Policy"])
                self.assertEqual(policy["default-src"], ["'self'"])
                self.assertEqual(policy["object-src"], ["'none'"])
                self.assertEqual(policy["base-uri"], ["'self'"])
                self.assertEqual(policy["form-action"], ["'self'"])
                self.assertEqual(policy["frame-ancestors"], ["'none'"])
                for directive in ("script-src", "style-src"):
                    sources = policy[directive]
                    self.assertEqual(sources[0], "'self'")
                    self.assertRegex(sources[1], r"^'nonce-[\w-]{16,}'$")
                    self.assertNotIn("'unsafe-inline'", sources)
                    self.assertNotIn("'unsafe-eval'", sources)
                # Tiers autorises = Google Analytics, et RIEN d'autre. Cloudflare Web Analytics n'a
                # besoin d'aucun hote ici : son script porte le nonce et il envoie ses mesures vers
                # /cdn-cgi/rum sur notre propre domaine ('self').
                hosts = {
                    name: {src for src in sources if re.match(r"https?://", src)}
                    for name, sources in policy.items()
                }
                self.assertEqual(hosts.pop("script-src"), {"https://www.googletagmanager.com"})
                self.assertEqual(
                    hosts.pop("connect-src"),
                    {"https://*.google-analytics.com", "https://*.analytics.google.com", "https://*.googletagmanager.com"},
                )
                self.assertEqual({name: h for name, h in hosts.items() if h}, {}, "hote tiers inattendu")

    def test_every_inline_script_and_style_carries_the_request_nonce(self):
        for url in self.public_urls():
            with self.subTest(url=url):
                response = self.client.get(url)
                nonce = re.search(r"'nonce-([\w-]+)'", response["Content-Security-Policy"]).group(1)
                scanner = _InlineCodeScanner()
                scanner.feed(response.content.decode())

                self.assertEqual(set(scanner.script_nonces) - {nonce}, set(), "script en ligne sans le bon nonce")
                self.assertEqual(set(scanner.style_nonces) - {nonce}, set(), "style en ligne sans le bon nonce")

    def test_inline_code_is_actually_present_so_the_check_is_meaningful(self):
        scanner = _InlineCodeScanner()
        scanner.feed(self.client.get(reverse("home")).content.decode())

        self.assertGreaterEqual(len(scanner.script_nonces), 3)  # GA, navigation, bandeau cookies
        self.assertGreaterEqual(len(scanner.style_nonces), 3)

    def test_no_inline_event_handlers_in_public_pages(self):
        for url in self.public_urls():
            with self.subTest(url=url):
                scanner = _InlineCodeScanner()
                scanner.feed(self.client.get(url).content.decode())

                self.assertEqual(scanner.handlers, [], "attribut on*= en ligne : bloque par la CSP, utiliser addEventListener")

    def test_nonce_is_different_on_every_request(self):
        nonces = {
            re.search(r"'nonce-([\w-]+)'", self.client.get(reverse("home"))["Content-Security-Policy"]).group(1)
            for _ in range(5)
        }

        self.assertEqual(len(nonces), 5)

    def test_admin_and_non_html_responses_are_left_alone(self):
        for url in (reverse("admin:login"), "/robots.txt", "/sitemap.xml", reverse("article_feed")):
            with self.subTest(url=url):
                self.assertNotIn("Content-Security-Policy", self.client.get(url))

    def test_report_only_mode_does_not_enforce(self):
        with override_settings(CSP_REPORT_ONLY=True):
            response = self.client.get(reverse("home"))

        self.assertIn("Content-Security-Policy-Report-Only", response)
        self.assertNotIn("Content-Security-Policy", response)

    def test_kill_switch_and_debug_disable_the_policy(self):
        for overrides in ({"CSP_ENABLED": False}, {"DEBUG": True}):
            with self.subTest(overrides=overrides), override_settings(**overrides):
                response = self.client.get(reverse("home"))
                self.assertNotIn("Content-Security-Policy", response)
                self.assertNotIn("nonce-", response.content.decode().split("<body")[0][:5000])

    def test_nginx_reference_policy_allows_the_same_analytics_hosts(self):
        """nginx pose sa propre CSP en plus : les deux s'additionnent, GA n'est autorise que si les DEUX le permettent."""
        raw = Path(settings.BASE_DIR, "nginx").read_text(encoding="utf-8")
        nginx_policy = _directives(re.search(r'add_header Content-Security-Policy "([^"]+)"', raw).group(1))

        for host in settings.CSP_GOOGLE_ANALYTICS_SCRIPT_SRC + settings.CSP_CLOUDFLARE_ANALYTICS_SCRIPT_SRC:
            self.assertIn(host, nginx_policy["script-src"])
        # Tout ce que Django autorise en connect-src doit l'etre aussi cote nginx (intersection)
        for host in settings.CSP_DIRECTIVES["connect-src"]:
            self.assertIn(host, nginx_policy["connect-src"])
        # La balise Cloudflare envoie ses mesures a notre domaine : aucun hote Cloudflare en connect-src
        self.assertFalse([h for h in nginx_policy["connect-src"] if "cloudflare" in h])

    def test_google_analytics_only_loads_after_cookie_consent(self):
        """Conformite : aucune requete vers Google tant que l'utilisateur n'a pas clique Accepter."""
        html = self.client.get(reverse("home")).content.decode()
        scripts = re.findall(r"<script nonce=[^>]*>(.*?)</script>", html, re.S)
        loaders = [code for code in scripts if "googletagmanager.com/gtag/js" in code]

        self.assertEqual(len(loaders), 2)  # chargeur de l'en-tete (visiteur deja consentant) + bandeau cookies
        head_loader = next(code for code in loaders if "cookie-banner" not in code)
        # le chargeur de l'en-tete sort AVANT tout chargement si le consentement n'est pas "accepted"
        guard = head_loader.index("localStorage.getItem('cookie_consent') !== 'accepted'")
        self.assertLess(guard, head_loader.index("googletagmanager.com"))
        self.assertIn("return;", head_loader[guard:guard + 120])
        # dans le bandeau, loadGA() n'est appele que par le clic sur Accepter
        banner = next(code for code in loaders if "cookie-banner" in code)
        calls = [m.start() for m in re.finditer(r"loadGA\(\);", banner)]
        self.assertEqual(len(calls), 1)
        self.assertGreater(calls[0], banner.index("getElementById('cookie-accept')"))
        self.assertLess(calls[0], banner.index("getElementById('cookie-reject')"))

    @override_settings(ROOT_URLCONF="core.test_urls")
    def test_server_error_page_gets_its_own_minimal_policy(self):
        client = Client(raise_request_exception=False)

        with self.assertLogs("django.request", level="ERROR"):
            response = client.get("/boom/")

        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "Erreur 500", status_code=500)
        policy = _directives(response["Content-Security-Policy"])
        self.assertEqual(policy["default-src"], ["'none'"])
        self.assertEqual(policy["style-src"], ["'unsafe-inline'"])  # <style> de templates/500.html
        self.assertNotIn("script-src", policy)


PRODUCTION_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}


class VersionedStaticFilesTests(TestCase):
    """Production : fichiers statiques a empreinte (app.<hash>.js).

    nginx et Cloudflare servent /static/ en cache immutable 30 jours : sans empreinte dans le nom,
    la montee d'Unfold 0.80 -> 0.108 a laisse l'admin charger d'anciens CSS/JS (adminTheme is not
    defined...). Ces tests rejouent le collectstatic du deploiement avec le stockage de production.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.static_root = tempfile.mkdtemp()
        cls._override = override_settings(STORAGES=PRODUCTION_STORAGES, STATIC_ROOT=cls.static_root)
        cls._override.enable()
        call_command("collectstatic", interactive=False, verbosity=0, clear=True)

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls.static_root, ignore_errors=True)
        super().tearDownClass()

    def test_collectstatic_succeeds_and_writes_a_manifest(self):
        self.assertTrue((Path(self.static_root) / "staticfiles.json").is_file())

    def test_static_urls_carry_a_content_hash(self):
        for name in (
            "unfold/js/app.js", "unfold/css/styles.css", "css/output.css",
            "fonts/inter-latin-wght-normal.woff2", "django_ckeditor_5/dist/bundle.js", "css/ckeditor-admin.v1.css",
        ):
            with self.subTest(name=name):
                stem, dot, extension = name.rpartition(".")
                self.assertRegex(static(name), rf"^/static/{re.escape(stem)}\.[0-9a-f]{{12}}\.{extension}$")

    def test_tailwind_source_files_are_not_published(self):
        # `@import "tailwindcss"` n'est pas une reference CSS : il ferait echouer collectstatic
        self.assertEqual(list(Path(self.static_root).rglob("input*.css")), [])

    def test_pages_only_reference_static_files_that_exist(self):
        for url in (reverse("home"), reverse("contact"), reverse("admin:login")):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                referenced = set(re.findall(r'(?:src|href)="(/static/[^"?]+)', html))

                self.assertTrue(referenced)
                for path in referenced:
                    self.assertTrue(
                        (Path(self.static_root) / path.removeprefix("/static/")).is_file(), f"fichier manquant : {path}"
                    )
                    # versionne : nom de la forme nom.<12 hex>.ext
                    self.assertRegex(path, r"\.[0-9a-f]{12}\.[a-z0-9]+$", f"URL non versionnee : {path}")

    def test_obsolete_staticfiles_storage_setting_is_gone(self):
        raw = Path(settings.BASE_DIR, "config", "settings.py").read_text(encoding="utf-8")

        self.assertNotRegex(raw, r"^STATICFILES_STORAGE\s*=")


class UrlconfImportTests(SimpleTestCase):
    def test_urlconf_import_does_not_need_collected_static_files(self):
        """deploy.sh lance `migrate` (qui charge les URL) AVANT `collectstatic` : l'import de config.urls
        ne doit donc pas lire le manifeste des statiques (ancien bug : ValueError sur favicon.ico)."""
        original = sys.modules["config.urls"]
        with tempfile.TemporaryDirectory() as empty_root, override_settings(
            STORAGES=PRODUCTION_STORAGES, STATIC_ROOT=empty_root
        ):
            try:
                del sys.modules["config.urls"]
                clear_url_caches()
                importlib.import_module("config.urls")
            finally:
                sys.modules["config.urls"] = original
                clear_url_caches()


class ArticleCleanupTests(TestCase):
    """Nettoyage des <h1> des anciens articles (core/article_cleanup.py)."""

    TITLE = "Deployer une application Django"

    def test_duplicate_title_is_removed_but_only_when_it_is_the_first_heading(self):
        html = "<h1>Deployer une application Django</h1><h2>Intro</h2><p>Texte</p>"

        cleaned, changes = clean_article_html(html, self.TITLE)

        self.assertEqual(cleaned, "<h2>Intro</h2><p>Texte</p>")
        self.assertEqual(changes["titre en double supprimé"], 1)

    def test_section_h1_become_h2_and_sentences_become_paragraphs(self):
        html = (
            "<h1>Le deploiement d'une application est une etape critique. Une mauvaise conf.</h1>"
            '<h1 style="text-align:center;">1. Preparer le serveur</h1><h3>Sous-section</h3>'
        )

        cleaned, changes = clean_article_html(html, self.TITLE)

        self.assertIn("<p>Le deploiement d'une application est une etape critique. Une mauvaise conf.</p>", cleaned)
        self.assertIn('<h2 style="text-align:center;">1. Preparer le serveur</h2>', cleaned)  # attributs conserves
        self.assertIn("<h3>Sous-section</h3>", cleaned)  # les h3 ne bougent pas
        self.assertEqual(changes["h1 → paragraphe (phrase)"], 1)
        self.assertEqual(changes["h1 → h2 (titre de section)"], 1)

    def test_empty_headings_and_spacer_paragraphs_are_removed(self):
        html = "<h1>&nbsp;</h1><h2></h2><p>&nbsp;</p><p><br /></p><p>Vrai texte</p><h3>  </h3>"

        cleaned, changes = clean_article_html(html, self.TITLE)

        self.assertEqual(cleaned, "<p>Vrai texte</p>")
        self.assertEqual(changes["titre vide supprimé"], 3)
        self.assertEqual(changes["paragraphe vide supprimé"], 2)

    def test_text_content_is_never_altered(self):
        html = "<h1>Titre A</h1><p>Un <strong>texte</strong> &amp; du <code>code</code></p><h1>Titre B</h1><pre>x = 1</pre>"

        cleaned, _ = clean_article_html(html, self.TITLE)

        def words(fragment):
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).split()

        self.assertEqual(words(cleaned), words(html))

    def test_cleanup_is_idempotent_and_leaves_well_formed_articles_alone(self):
        html = "<h2>Intro</h2><p>Texte</p><ul><li>a</li></ul><pre><code>x</code></pre>"
        messy = "<h1>Deployer une application Django</h1><h1>1. Etape</h1><p>&nbsp;</p><p>Texte</p>"

        self.assertEqual(clean_article_html(html, self.TITLE), (html, {}))
        once, _ = clean_article_html(messy, self.TITLE)
        self.assertEqual(clean_article_html(once, self.TITLE), (once, {}))

    def test_command_simulates_by_default_and_requires_a_backup_to_write(self):
        article = _make_article("sale", title=self.TITLE, content="<h1>1. Etape</h1><p>Texte</p>")
        out = tempfile.mkdtemp()

        call_command("clean_article_headings", stdout=StringIO())
        article.refresh_from_db()
        self.assertEqual(article.content, "<h1>1. Etape</h1><p>Texte</p>")  # simulation : rien d'ecrit
        with self.assertRaises(CommandError):
            call_command("clean_article_headings", apply=True, stdout=StringIO())

        backup = Path(out) / "sauvegarde.json"
        call_command("clean_article_headings", apply=True, backup=str(backup), stdout=StringIO())
        article.refresh_from_db()
        self.assertEqual(article.content, "<h2>1. Etape</h2><p>Texte</p>")
        saved = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(saved[0]["content"], "<h1>1. Etape</h1><p>Texte</p>")  # contenu ORIGINAL sauvegarde
        shutil.rmtree(out, ignore_errors=True)


class ArticleTypographyTests(TestCase):
    """Les classes `prose` des templates ne servent a rien sans le plugin Typography compile dans output.css."""

    def test_compiled_css_contains_the_typography_rules(self):
        css = Path(settings.BASE_DIR, "static", "css", "output.css").read_text(encoding="utf-8")

        self.assertGreater(css.count(".prose"), 100)
        self.assertIn(".prose-invert", css)
        # citations sans guillemets automatiques (encadres d'avertissement)
        self.assertRegex(css, r"\.prose blockquote p:first-of-type::?before[^{]*\{content:none\}")

    def test_legal_page_uses_the_dark_variant(self):
        """Sans prose-invert, le plugin donne du texte gris fonce illisible sur le fond sombre du site."""
        LegalPage.objects.create(title="cookies", slug="cookies", content="<h2>Cookies</h2><p>Texte</p>")

        html = self.client.get(reverse("legal_page", args=["cookies"])).content.decode()

        self.assertRegex(html, r'class="prose prose-invert[^"]*"')

    def test_ckeditor_tables_scroll_instead_of_widening_the_page(self):
        # L'utilitaire Tailwind .table { display: table } s'appliquait a <figure class="table"> :
        # overflow-x etait alors ignore et le tableau elargissait la page sur telephone.
        css = Path(settings.BASE_DIR, "static", "css", "output.css").read_text(encoding="utf-8")

        rule = re.search(r"\.prose figure\.table\{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        self.assertIn("display:block", rule.group(1))
        self.assertIn("overflow-x:auto", rule.group(1))

    def test_legal_pages_have_their_own_title_and_description(self):
        LegalPage.objects.create(title="confidentialite", slug="confidentialite", content="<p>Texte</p>")

        html = self.client.get(reverse("legal_page", args=["confidentialite"])).content.decode()

        self.assertIn("<title>Politique de Confidentialité | Horus Global</title>", html)
        self.assertRegex(html, r'<meta name="description" content="Politique de Confidentialité du site')
        self.assertIn('content="Politique de Confidentialité · Horus Global Services"', html)
        self.assertNotIn("Applications web Django sécurisées au Sénégal | Horus Global</title>", html)

    def test_article_page_keeps_the_dark_variant_and_blockquote_styling(self):
        _make_article("a", content="<blockquote><p>Citation</p></blockquote>")

        html = self.client.get(reverse("article_detail", args=["a"])).content.decode()

        self.assertIn("prose-invert", html)
        self.assertIn("prose-blockquote:not-italic", html)


class DarkThemeAndIconsTests(TestCase):
    """Mode sombre noir, icones SVG inline (core/templatetags/icons.py), aucun emoji affiche."""

    # Pictogrammes emoji ; U+2713 (coche typographique) n'en fait pas partie.
    EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-✒✔-➿⭐]")

    @classmethod
    def setUpTestData(cls):
        _make_article(
            "a",
            title="\U0001F680 Deployer",
            summary="⚡ Rapide",
            content="<h2>⚙️ 1. Serveur</h2><blockquote><p>⚠️ <strong>Piege</strong> → ok</p></blockquote>",
        )
        _make_project("p", title="\U0001F4BC Projet", description="\U0001F680 Lancement ✓", is_featured=True)

    def render(self, source, **context):
        from django.template import Context, Template

        return Template("{% load icons %}" + source).render(Context(context))

    def test_icon_tag_renders_inline_lucide_and_brand_svgs(self):
        lucide = self.render('{% icon "zap" "w-5 h-5" %}')
        brand = self.render('{% icon "python" "w-8 h-8" %}')

        self.assertIn('<svg class="w-5 h-5"', lucide)
        self.assertIn('stroke="currentColor"', lucide)
        self.assertIn('aria-hidden="true"', lucide)
        self.assertIn('fill="currentColor"', brand)
        self.assertIn("<path d=", brand)

    def test_icon_tag_with_label_is_announced(self):
        html = self.render('{% icon "lock-keyhole" label="Sécurité" %}')

        self.assertIn('role="img" aria-label="Sécurité"', html)
        self.assertNotIn("aria-hidden", html)

    def test_unknown_icon_fails_loudly(self):
        from django.template import TemplateSyntaxError

        with self.assertRaises(TemplateSyntaxError):
            self.render('{% icon "inexistante" %}')

    def test_sans_emoji_keeps_typography(self):
        out = self.render(
            "{{ v|sans_emoji }}", v="⚠️ Attention → ✓ • — \U0001F468‍\U0001F4BB fin"
        )

        self.assertEqual(out, "Attention → ✓ • — fin")

    def test_public_pages_show_no_emoji(self):
        urls = [
            reverse("home"), reverse("about"), reverse("services"), reverse("skills"), reverse("portfolio"),
            reverse("blog"), reverse("contact"), reverse("search") + "?q=Deployer", reverse("search") + "?q=Projet",
            reverse("article_detail", args=["a"]),
            reverse("project_detail", args=["p"]), "/page-introuvable/",
        ]
        for url in urls:
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertEqual(self.EMOJI.findall(html), [])

    def test_article_content_keeps_its_text_without_emoji(self):
        html = self.client.get(reverse("article_detail", args=["a"])).content.decode()

        self.assertIn("<h2>1. Serveur</h2>", html)
        self.assertIn("<strong>Piege</strong> → ok", html)

    def test_theme_is_black_with_neutral_text(self):
        source = (Path(settings.BASE_DIR) / "static" / "src" / "input.css").read_text(encoding="utf-8")
        base = (TEMPLATES_DIR / "core" / "base.html").read_text(encoding="utf-8")

        self.assertIn("--color-dark:   #0a0a0a;", source)
        self.assertIn("--color-gray-400: #a3a3a3;", source)
        self.assertNotIn("--color-white:", source)
        self.assertIn('<meta name="theme-color" content="#0a0a0a">', base)
        for old in ("#16120e", "#1f1a15", "#f0ece4", "#f7f2ea"):
            for path in [*_template_files(), Path(settings.BASE_DIR) / "static" / "src" / "input.css"]:
                with self.subTest(couleur=old, fichier=path.name):
                    self.assertNotIn(old, path.read_text(encoding="utf-8"))

    def test_only_the_logo_keeps_the_gold(self):
        """Blanc et gris partout ; l'or (#d6a249) ne sert plus qu'au halo du logo."""
        source = (Path(settings.BASE_DIR) / "static" / "src" / "input.css").read_text(encoding="utf-8")
        gold = re.compile(r"\b(?:ocre|terre)-\d|rgba\((?:214, ?162, ?73|184, ?87, ?46),|#25D366", re.I)

        self.assertIn("--color-accent: #e5e5e5;", source)
        self.assertIn("--color-logo:   #d6a249;", source)
        self.assertEqual(source.count("#d6a249"), 1)
        for path in [*_template_files(), Path(settings.BASE_DIR) / "static" / "src" / "input.css"]:
            with self.subTest(fichier=path.name):
                self.assertEqual(gold.findall(path.read_text(encoding="utf-8")), [])

        html = self.client.get(reverse("home")).content.decode()
        self.assertIn("shadow-logo/20", html)
        self.assertNotIn("#d6a249", html)  # l'or vient de la CSS (shadow-logo), pas de la page


class SecurityHardeningTests(SimpleTestCase):
    """Audit de securite du 2026-12-14 (H1, B1, B2)."""

    NGINX = Path(settings.BASE_DIR) / "nginx"

    def _locations(self):
        """{prefixe de location: corps} du fichier nginx du depot (copie du serveur)."""
        text = self.NGINX.read_text(encoding="utf-8")
        return dict(re.findall(r"^\s*location\s+([^{]+?)\s*\{(.*?)^\s*\}", text, re.M | re.S))

    def test_admin_login_is_rate_limited_by_nginx(self):
        body = self._locations().get("= /admin-horus/login/")
        self.assertIsNotNone(body, "location = /admin-horus/login/ absente du fichier nginx")
        self.assertIn("limit_req zone=login", body)
        self.assertIn("proxy_pass http://unix:", body)
        self.assertIn("include proxy_params;", body)
        # Le chemin doit rester celui de l'admin Django, sinon la limite ne protege plus rien.
        self.assertEqual(reverse("admin:login"), "/admin-horus/login/")

    def test_locations_with_add_header_keep_security_headers(self):
        # Un add_header dans une location annule ceux du bloc server : chaque location qui
        # en pose doit repeter nosniff, HSTS et une CSP.
        checked = 0
        for prefix, body in self._locations().items():
            if "add_header" not in body:
                continue
            checked += 1
            with self.subTest(location=prefix):
                self.assertIn('X-Content-Type-Options "nosniff" always', body)
                self.assertIn("Strict-Transport-Security", body)
                self.assertIn("Content-Security-Policy", body)
        self.assertGreaterEqual(checked, 2)

    def test_admin_passwords_need_12_characters(self):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            validate_password("Kq7#vLp2!x")  # 10 caracteres
        validate_password("Kq7#vLp2!xWm9$")

    def test_prod_settings_ignore_x_forwarded_host(self):
        import os
        import subprocess

        env = {
            **os.environ,
            "ENV": "prod",
            "DEBUG": "False",
            "DJANGO_SECRET_KEY": "test-only-" + "x" * 50,
            "DB_ENGINE": "django.db.backends.sqlite3",
        }
        code = (
            "import config.settings as s; "
            "print(s.IS_PROD, getattr(s, 'USE_X_FORWARDED_HOST', False))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=settings.BASE_DIR, env=env,
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(out, ["True", "False"])


class SentrySettingsTests(TestCase):
    """Sentry : inactif sans SENTRY_DSN, et jamais de données personnelles."""

    CODE = (
        "import json, sentry_sdk, config.settings as s; "
        "c = sentry_sdk.get_client(); o = c.options if c.is_active() else {}; "
        "print(json.dumps([c.is_active(), o.get('send_default_pii'), "
        "o.get('include_local_variables'), o.get('environment'), "
        "o.get('max_request_body_size')]))"
    )

    def run_settings(self, **extra):
        import os
        import subprocess

        env = {k: v for k, v in os.environ.items() if not k.startswith("SENTRY_")}
        env.update(DJANGO_SECRET_KEY="test-only-" + "x" * 50, **extra)
        out = subprocess.run(
            [sys.executable, "-c", self.CODE], cwd=settings.BASE_DIR, env=env,
            capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()[-1]
        return json.loads(out)

    def test_inactive_without_dsn(self):
        self.assertEqual(self.run_settings(SENTRY_DSN="")[0], False)

    def test_active_without_pii_with_dsn(self):
        active, pii, local_vars, environment, body = self.run_settings(
            SENTRY_DSN="https://cle-test@o0.ingest.de.sentry.io/0"
        )
        self.assertTrue(active)
        self.assertIs(pii, False)
        self.assertIs(local_vars, False)
        self.assertEqual(environment, "production")
        self.assertEqual(body, "never")
