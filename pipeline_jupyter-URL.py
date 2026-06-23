import asyncio
import re
import os
import time
import logging
import json
from datetime import datetime
from urllib.parse import urlparse, urlunparse

from pymongo import MongoClient, UpdateOne
import requests
import urllib3
from playwright.async_api import async_playwright

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Configuration du logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURATION
# ==========================================
MONGO_URI = "mongodb://uprospectprodetails:15JYU76fd2Z085auXt@57.129.18.234:27017/prospectdatasetprodetails?authSource=prospectdatasetprodetails"
DB_NAME = "prospectdatasetprodetails"
COLLECTION_NAME = "companies"

SOCIAL_DOMAINS = {
    'facebook': ['facebook.com'],
    'linkedin': ['linkedin.com'],
    'twitter': ['twitter.com', 'x.com'],
    'instagram': ['instagram.com'],
    'youtube': ['youtube.com', 'youtu.be'],
    'reddit': ['reddit.com']
}

IGNORE_KEYWORDS = ['sharer', 'share', 'intent', 'sharing', 'plugins', 'embed',
                   'login', 'signup', 'oauth', 'dialog', 'widgets', 'submit', 'shareArticle']
NETWORKS = ['facebook', 'linkedin', 'twitter', 'instagram', 'youtube', 'reddit']

PRIORITY_KEYWORDS = [
    'contact', 'about', 'a-propos', 'apropos', 'nous',
    'qui-sommes-nous', 'equipe', 'team', 'follow', 'social', 'reseau', 'communaute'
]

DESKTOP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"

# ==========================================
# SCRIPTS JS POUR L'EXTRACTION PLAYWRIGHT
# ==========================================
DEEP_SCAN_JS = '''() => {
    const urls = [];
    document.querySelectorAll('a').forEach(a => { if (a.href) urls.push(a.href); });
    document.querySelectorAll('[data-href], [data-url], [data-link]').forEach(el => {
        if (el.dataset.href) urls.push(el.dataset.href);
        if (el.dataset.url) urls.push(el.dataset.url);
        if (el.dataset.link) urls.push(el.dataset.link);
    });
    document.querySelectorAll('iframe').forEach(f => { if (f.src) urls.push(f.src); });
    document.querySelectorAll('link[href]').forEach(l => { if (l.href) urls.push(l.href); });
    return urls.filter(u => u && u.startsWith('http'));
}'''

INTERNAL_LINKS_JS = '''() => {
    return Array.from(document.querySelectorAll('a')).map(a => {
        return { href: a.href, text: a.innerText || '' };
    });
}'''

# ==========================================
# UTILITAIRES
# ==========================================
def clean_social_url(url):
    try:
        parsed = urlparse(url)
        clean_path = parsed.path.rstrip('/')
        clean = urlunparse((parsed.scheme, parsed.netloc, clean_path, '', '', ''))
        clean = clean.rstrip('\\.,;)]')
        return clean
    except:
        return url

def extract_social_from_urls(urls_list, networks_to_search):
    found_links = {net: None for net in networks_to_search}
    for url in urls_list:
        if not url: continue
        url_lower = url.lower()
        if any(ignore in url_lower for ignore in IGNORE_KEYWORDS):
            continue
        for network in networks_to_search:
            if found_links[network] is None:
                if any(domain in url_lower for domain in SOCIAL_DOMAINS[network]):
                    found_links[network] = clean_social_url(url)
    return found_links

def extract_social_from_raw_html(html, networks_to_search):
    found_links = {net: None for net in networks_to_search}
    all_domains = []
    for domains in SOCIAL_DOMAINS.values():
        all_domains.extend(domains)
    domains_pattern = '|'.join(re.escape(d) for d in all_domains)
    pattern = rf'https?://(?:www\.)?(?:{domains_pattern})/[^\s\'"<>\\,;)\]]*'
    matches = re.findall(pattern, html, re.IGNORECASE)

    for url in matches:
        url_lower = url.lower()
        if any(ignore in url_lower for ignore in IGNORE_KEYWORDS):
            continue
        for network in networks_to_search:
            if found_links[network] is None:
                if any(domain in url_lower for domain in SOCIAL_DOMAINS[network]):
                    found_links[network] = clean_social_url(url)
    return found_links

def merge_found(existing, new_found):
    for net, url in new_found.items():
        if url is not None and existing.get(net) is None:
            existing[net] = url
    return existing

def count_found(found_dict):
    return sum(1 for v in found_dict.values() if v is not None)

# ==========================================
# MOTEURS DE SCAN
# ==========================================
async def turbo_http_scan(url, networks_to_search):
    """Couche 1 : Mode Turbo sans navigateur pour aller vite"""
    try:
        resp = await asyncio.to_thread(
            requests.get, url, timeout=5, verify=False,
            headers={'User-Agent': DESKTOP_UA,
                     'Accept': 'text/html,application/xhtml+xml',
                     'Accept-Language': 'fr-FR,fr;q=0.9'}
        )
        html = resp.text if resp.status_code < 400 else None
        if html:
            found = extract_social_from_raw_html(html, networks_to_search)
            return (html, found)
        return (None, {net: None for net in networks_to_search})
    except Exception:
        return (None, {net: None for net in networks_to_search})

async def scan_page_deep(page, networks_to_search):
    """Scan avec Playwright en scrollant et récupérant des infos cachées"""
    found = {net: None for net in networks_to_search}
    try:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(1000)
    except: pass

    try:
        deep_urls = await page.evaluate(DEEP_SCAN_JS)
        js_found = extract_social_from_urls(deep_urls, networks_to_search)
        found = merge_found(found, js_found)
    except: pass

    try:
        html = await page.content()
        raw_found = extract_social_from_raw_html(html, networks_to_search)
        found = merge_found(found, raw_found)
    except: pass
    return found

async def google_search_social(company_name, networks_to_search, browser):
    """Couche 4 : Si rien n'est trouvé, recherche sur Google"""
    found = {net: None for net in networks_to_search}
    if not company_name: return found
    site_filters = []
    for net in networks_to_search:
        for domain in SOCIAL_DOMAINS[net]:
            site_filters.append(f"site:{domain}")
    query = f'"{company_name}" {" OR ".join(site_filters)}'
    search_url = f"https://www.google.com/search?q={requests.utils.quote(query)}&hl=fr&num=10"
    
    context = None
    try:
        context = await browser.new_context(user_agent=DESKTOP_UA, ignore_https_errors=True)
        page = await context.new_page()
        await page.goto(search_url, timeout=10000, wait_until='domcontentloaded')
        await page.wait_for_timeout(2000)
        html = await page.content()
        result_urls = re.findall(r'/url\?q=(https?://[^&]+)', html)
        result_urls += re.findall(r'href="(https?://(?:www\.)?(?:facebook|linkedin|twitter|x|instagram|youtube|reddit)\.com/[^"]+)"', html)
        for url in result_urls:
            url_lower = url.lower()
            if any(ignore in url_lower for ignore in IGNORE_KEYWORDS):
                continue
            for network in networks_to_search:
                if found[network] is None:
                    if any(domain in url_lower for domain in SOCIAL_DOMAINS[network]):
                        found[network] = clean_social_url(url)
    except: pass
    finally:
        if context: await context.close()
    return found

async def process_company(browser, company_name, url, networks_to_search):
    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    all_found = {net: None for net in networks_to_search}

    logger.info(f"   ⚡ Couche 1 : Scan turbo HTTP pour {url}...")
    turbo_html, turbo_found = await turbo_http_scan(url, networks_to_search)
    if turbo_html is None:
        logger.warning(f"   💀 Test HTTP échoué — site inaccessible : {url}")
        return all_found
    
    all_found = merge_found(all_found, turbo_found)
    if count_found(all_found) == len(networks_to_search):
        return all_found

    logger.info(f"   🖥️ Couche 2 : Playwright desktop pour {url}...")
    context = None
    try:
        context = await browser.new_context(user_agent=DESKTOP_UA, ignore_https_errors=True)
        page = await context.new_page()
        queue = [url]
        visited = set()
        pages_visited = 0

        while queue and pages_visited < 3:
            current_url = queue.pop(0)
            if current_url in visited: continue
            visited.add(current_url)
            pages_visited += 1

            try:
                response = await page.goto(current_url, timeout=8000, wait_until='domcontentloaded')
                if response and response.status >= 400: continue
            except: continue

            try:
                html = await page.content()
                if "cloudflare" in html.lower() and "checking your browser" in html.lower(): continue
                page_found = await scan_page_deep(page, networks_to_search)
                all_found = merge_found(all_found, page_found)

                if count_found(all_found) == len(networks_to_search): break

                # Récupérer les liens internes (prioritaires: contact, apropos...)
                if pages_visited == 1:
                    try:
                        links_data = await page.evaluate(INTERNAL_LINKS_JS)
                        priority_urls = []
                        other_urls = []
                        for item in links_data:
                            link_href = item.get('href', '')
                            link_text = item.get('text', '').lower()
                            if link_href.startswith(base_url) and link_href not in visited:
                                link_href_lower = link_href.lower()
                                if any(kw in link_href_lower or kw in link_text for kw in PRIORITY_KEYWORDS):
                                    if link_href not in priority_urls: priority_urls.append(link_href)
                                else:
                                    if link_href not in other_urls: other_urls.append(link_href)
                        for p_url in priority_urls:
                            if p_url not in queue: queue.append(p_url)
                        for o_url in other_urls:
                            if o_url not in queue: queue.append(o_url)
                    except: pass
            except: continue
    except: pass
    finally:
        if context: await context.close()

    if count_found(all_found) == len(networks_to_search):
        return all_found

    logger.info(f"   📱 Couche 3 : Tentative mobile (iPhone) pour {url}...")
    context_mobile = None
    try:
        context_mobile = await browser.new_context(user_agent=MOBILE_UA, viewport={'width': 390, 'height': 844}, ignore_https_errors=True)
        page_mobile = await context_mobile.new_page()
        try:
            await page_mobile.goto(url, timeout=8000, wait_until='domcontentloaded')
            mobile_found = await scan_page_deep(page_mobile, networks_to_search)
            all_found = merge_found(all_found, mobile_found)
        except: pass
    except: pass
    finally:
        if context_mobile: await context_mobile.close()

    if count_found(all_found) > 0:
        return all_found

    # PAS DE GOOGLE POUR LE MOMENT
    # logger.info(f"   🔍 Couche 4 : Recherche Google pour {company_name}...")
    # google_found = await google_search_social(company_name, networks_to_search, browser)
    # all_found = merge_found(all_found, google_found)

    return all_found

# ==========================================
# GESTION DE LA PROGRESSION
# ==========================================
PROGRESS_FILE = 'pipeline_progress.json'

def load_progress():
    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except: pass
    return {
        'total_processed': 0,
        'total_found': 0,
        'start_time': datetime.utcnow().isoformat()
    }

def save_progress(prog):
    with open(PROGRESS_FILE, 'w', encoding='utf-8') as f:
        json.dump(prog, f, indent=2)

# ==========================================
# BOUCLE PRINCIPALE POUR JUPYTER
# ==========================================
async def main_loop():
    logger.info("Connexion à MongoDB...")
    client = MongoClient(MONGO_URI)
    db = client[DB_NAME]
    collection = db[COLLECTION_NAME]

    progress_data = load_progress()
    session_start_time = time.time()
    batch_count = 0
    current_batch_size = 50
    consecutive_fast = 0
    consecutive_slow = 0

    async with async_playwright() as p:
        logger.info("Démarrage du navigateur Playwright...")
        browser = await p.chromium.launch(headless=True, args=["--disable-dev-shm-usage", "--no-sandbox", "--disable-gpu"])

        while True:
            query = {
                "$and": [
                    {
                        "$or": [
                            { "url": { "$ne": None } },
                            { "domains.0": { "$exists": True } }
                        ]
                    },
                    {
                        "$or": [
                            { "socialAccounts.facebook": { "$in": [None, ""] } },
                            { "socialAccounts.linkedin": { "$in": [None, ""] } },
                            { "socialAccounts.twitter": { "$in": [None, ""] } },
                            { "socialAccounts.instagram": { "$in": [None, ""] } },
                            { "socialAccounts.youtube": { "$in": [None, ""] } },
                            { "socialAccounts.reddit": { "$in": [None, ""] } }
                        ]
                    },
                    { "_lastScrapeAttempt": { "$exists": False } }
                ]
            }

            total_remaining = collection.count_documents(query)

            logger.info(f"Recherche de documents à traiter (Lot actuel: {current_batch_size})...")
            cursor = collection.find(query).limit(current_batch_size)
            documents = list(cursor)

            if not documents:
                logger.info("Aucun nouveau document à traiter pour le moment. Attente de 60 secondes...")
                await asyncio.sleep(60)
                continue

            # 1. TRIER PAR NOMBRE DE RÉSEAUX NULL (SCORE)
            for doc in documents:
                score = 0
                socials = doc.get('socialAccounts', {})
                for net in NETWORKS:
                    if socials.get(net) in [None, ""]:
                        score += 1
                doc['_score'] = score
            
            documents.sort(key=lambda x: x['_score'], reverse=True)

            batch_count += 1
            batch_start_time = time.time()
            batch_found = 0
            batch_inaccessible = 0
            operations = []
            
            for doc in documents:
                try:
                    doc_id = doc['_id']
                    company_name = doc.get('companyName', '')
                    url = doc.get('url')
                    score = doc.get('_score', 0)
                    
                    if not url and doc.get('domains'):
                        url = doc['domains'][0]
                    
                    if url and not url.startswith('http'):
                        url = f"https://{url}"

                    if not url:
                        # 2. GROUPE B (sans URL) : Ignorer pour le moment
                        batch_inaccessible += 1
                        operations.append(UpdateOne({'_id': doc_id}, {'$set': {'_lastScrapeAttempt': datetime.utcnow()}}))
                        continue
                    
                    # 2. GROUPE A (avec URL) :
                    logger.info(f"🎯 [Score {score}/6] {company_name} → {score} réseaux à trouver")
                    
                    socials_existing = doc.get('socialAccounts', {})
                    networks_to_search = []
                    for net in NETWORKS:
                        if socials_existing.get(net) in [None, ""]:
                            networks_to_search.append(net)
                    
                    if not networks_to_search:
                        operations.append(UpdateOne({'_id': doc_id}, {'$set': {'_lastScrapeAttempt': datetime.utcnow()}}))
                        continue

                    found_socials = await process_company(browser, company_name, url, networks_to_search)

                    if count_found(found_socials) > 0:
                        batch_found += 1
                    else:
                        batch_inaccessible += 1

                    set_fields = {
                        '_lastScrapeAttempt': datetime.utcnow()
                    }
                    
                    # 3. RÈGLE ABSOLUE - NE JAMAIS ÉCRASER
                    for net, link in found_socials.items():
                        existing_val = socials_existing.get(net)
                        if link and existing_val in [None, ""]:
                            set_fields[f"socialAccounts.{net}"] = link
                    
                    operations.append(UpdateOne({'_id': doc_id}, {'$set': set_fields}))
                except Exception as e:
                    company_name_for_err = doc.get('companyName', 'Inconnue') if isinstance(doc, dict) else 'Inconnue'
                    logger.error(f"⚠️ Erreur sur {company_name_for_err} : {e}")
                    batch_inaccessible += 1
                    if isinstance(doc, dict) and '_id' in doc:
                        operations.append(UpdateOne({'_id': doc['_id']}, {'$set': {'_lastScrapeAttempt': datetime.utcnow()}}))
                    continue

            if operations:
                collection.bulk_write(operations, ordered=False)

            batch_duration = time.time() - batch_start_time
            avg_time = batch_duration / len(documents) if documents else 0

            # VITESSE ADAPTATIVE
            if avg_time < 5:
                consecutive_fast += 1
                consecutive_slow = 0
                if consecutive_fast >= 3:
                    current_batch_size = 100
            elif avg_time > 15:
                consecutive_slow += 1
                consecutive_fast = 0
                if consecutive_slow >= 2:
                    current_batch_size = 25
            else:
                consecutive_fast = 0
                consecutive_slow = 0

            # SAUVEGARDE DE PROGRESSION
            progress_data['total_processed'] += len(documents)
            progress_data['total_found'] += batch_found
            save_progress(progress_data)

            # RAPPORT EN TEMPS RÉEL
            logger.info(f"📊 Batch {batch_count} terminé :")
            logger.info(f"✅ {batch_found} trouvés / {batch_inaccessible} inaccessibles (ou introuvables)")
            logger.info(f"🕐 Temps moyen par entreprise : {avg_time:.1f}s")
            logger.info(f"📈 Total session : {progress_data['total_processed']} traités / Reste environ {total_remaining}")
            
            if total_remaining > 0 and avg_time > 0:
                est_seconds = total_remaining * avg_time
                est_hours = est_seconds / 3600
                logger.info(f"⏳ Temps restant estimé : {est_hours:.1f} heures")

            await asyncio.sleep(2) 

    logger.info("Fermeture de la connexion MongoDB.")
    client.close()

if __name__ == "__main__":
    try:
        # Configuration spécifique pour Jupyter (nest_asyncio) peut être nécessaire si boucle déjà active
        # import nest_asyncio
        # nest_asyncio.apply()
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        logger.info("Script arrêté par l'utilisateur.")
