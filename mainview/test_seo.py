"""SEO: robots.txt, sitemap.xml, мета-теги, canonical и JSON-LD."""
import json
import re

from django.test import TestCase, override_settings
from django.utils import translation

from mainview.seo import _dump_ld, page_seo

SITE = 'https://cargointer.kz'


@override_settings(CANONICAL_SITE_URL=SITE, ALLOWED_HOSTS=['*'])
class RobotsAndSitemapTests(TestCase):
    def test_robots_txt(self):
        resp = self.client.get('/robots.txt')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp['Content-Type'].startswith('text/plain'))
        body = resp.content.decode()
        self.assertIn('User-agent: *', body)
        self.assertIn('Disallow: /admin/', body)
        self.assertIn('Disallow: /profile/', body)
        self.assertIn(f'Sitemap: {SITE}/sitemap.xml', body)
        self.assertNotIn('Disallow: /\n', body)  # сайт целиком не закрыт

    def test_sitemap_uses_canonical_domain(self):
        resp = self.client.get('/sitemap.xml', HTTP_HOST='www.cargointer.kz')
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn(f'<loc>{SITE}/</loc>', body)
        self.assertIn(f'<loc>{SITE}/info/services/</loc>', body)
        self.assertIn(f'<loc>{SITE}/mainview/education/</loc>', body)
        self.assertNotIn('www.cargointer.kz', body)
        self.assertNotIn('/info/offer/', body)
        self.assertNotIn('/dibuyer/', body)


@override_settings(CANONICAL_SITE_URL=SITE, ALLOWED_HOSTS=['*'])
class HeadTagsTests(TestCase):
    def test_home_head(self):
        resp = self.client.get('/?utm_source=test', HTTP_HOST='www.cargointer.kz')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertEqual(html.count('<title>'), 1)
        title = re.search(r'<title>(.*?)</title>', html).group(1)
        self.assertIn('Тараз', title)
        self.assertIn('<meta name="description"', html)
        # canonical: основной домен, без www и query-string
        self.assertIn(f'<link rel="canonical" href="{SITE}/">', html)
        self.assertIn('<meta property="og:title"', html)
        ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1)
        data = json.loads(ld)
        self.assertEqual(data['@type'], 'LocalBusiness')
        self.assertEqual(data['address']['addressCountry'], 'KZ')
        self.assertEqual(data['makesOffer']['priceSpecification']['priceCurrency'], 'KZT')

    def test_info_page_head(self):
        resp = self.client.get('/info/services/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertEqual(html.count('<title>'), 1)
        self.assertIn('Услуги и тарифы', html)
        self.assertIn(f'<link rel="canonical" href="{SITE}/info/services/">', html)

    def test_education_and_news_have_description(self):
        for url in ('/mainview/education/', '/news/'):
            html = self.client.get(url).content.decode()
            self.assertEqual(html.count('<title>'), 1, url)
            self.assertIn('<meta name="description"', html, url)


class SeoHelpersTests(TestCase):
    def test_page_seo_formats_price(self):
        with translation.override('ru'):
            seo = page_seo('home', price=1859)
        self.assertIn('1 859 ₸/кг', seo['seo_title'])
        with translation.override('en'):
            seo = page_seo('home', price=1859)
        self.assertIn('1,859 ₸/kg', seo['seo_title'])

    def test_page_seo_fallback_for_missing_language(self):
        with translation.override('kk'):
            seo = page_seo('info_contacts', price=1859, fallback_title='Байланыс')
        self.assertEqual(seo['seo_title'], 'Байланыс — Inter Cargo')

    def test_ld_json_is_html_safe(self):
        raw = _dump_ld({'name': '</script><b>&'})
        self.assertNotIn('<', raw)
        self.assertNotIn('>', raw)
        self.assertEqual(json.loads(raw)['name'], '</script><b>&')
