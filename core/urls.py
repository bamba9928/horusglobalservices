from django.urls import path
from . import views
from .feeds import LatestArticlesFeed

urlpatterns = [
    path('', views.home, name='home'),
    path('services/', views.services, name='services'),
    path('a-propos/', views.about, name='about'),
    path('competences/', views.skills, name='skills'),
    path('blog/', views.blog, name='blog'),
    path('blog/<slug:slug>/', views.article_detail, name='article_detail'),
    path('portfolio/', views.portfolio, name='portfolio'),
    path('portfolio/<slug:slug>/', views.project_detail, name='project_detail'),
    path('contact/', views.contact, name='contact'),
    path('recherche/', views.search, name='search'),
    path('feed.xml', LatestArticlesFeed(), name='article_feed'),
    path('llms.txt', views.llms_txt, name='llms_txt'),
    path('legal/<slug:slug>/', views.legal_page_detail, name='legal_page'),
]
