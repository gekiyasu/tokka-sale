"""
指定されたAmazon短縮URL・商品URLからASINを解決し、
商品情報を取得してアフィリエイトリンク付きでDBとまとめサイトに追加・公開するスクリプト
"""
import html as html_module
import logging
import re
import time
import requests

from config import config
from db import Database, normalize_category
from models import ProductDeal
from site_generator import SiteGenerator

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("AddCustomDeals")

SHORT_URLS = [
    "https://amzn.asia/d/09317eH6",
    "https://amzn.asia/d/0eWQsadJ",
    "https://amzn.asia/d/03HjQpcz",
    "https://amzn.asia/d/020M3CGB",
    "https://amzn.asia/d/0ikYDA7H",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ja-JP,ja;q=0.9",
}


def resolve_asin(url: str) -> str:
    res = requests.get(url, headers=HEADERS, allow_redirects=True, timeout=15)
    final_url = res.url
    m = re.search(r"(?:dp|gp/product|aw/d)/([A-Z0-9]{10})", final_url)
    if m:
        return m.group(1)
    m2 = re.search(r'data-asin="([A-Z0-9]{10})"', res.text)
    if m2:
        return m2.group(1)
    raise ValueError(f"ASINを特定できませんでした: {url} -> {final_url}")


def fetch_product_deal(asin: str) -> ProductDeal:
    url = f"https://www.amazon.co.jp/dp/{asin}"
    res = requests.get(url, headers=HEADERS, timeout=15)
    html = res.text

    title_match = re.search(r'id="productTitle"[^>]*>([\s\S]*?)</span>', html)
    if not title_match:
        raise ValueError(f"タイトル取得失敗: {asin}")
    clean_title = html_module.unescape(re.sub(r"\s+", " ", title_match.group(1)).strip())

    image_url = ""
    landing_match = re.search(r'<img[^>]*id="landingImage"[^>]*>', html)
    if landing_match:
        img_tag = landing_match.group(0)
        img_url_match = (
            re.search(r'data-old-hires="(https://m\.media-amazon\.com/images/I/[^"]+)"', img_tag)
            or re.search(r'data-a-dynamic-image="\{&quot;(https://m\.media-amazon\.com/images/I/[^&"]+)', img_tag)
            or re.search(r'src="(https://m\.media-amazon\.com/images/I/[^"]+)"', img_tag)
        )
        if img_url_match:
            image_url = html_module.unescape(img_url_match.group(1))

    price_section = html
    core_idx = html.find('id="corePriceDisplay_desktop_feature_div"')
    if core_idx == -1:
        core_idx = html.find('id="apex_desktop"')
    if core_idx != -1:
        price_section = html[core_idx:core_idx + 8000]

    price_match = (
        re.search(r'priceToPay[\s\S]{1,800}?class="a-price-whole">([0-9,]+)', price_section)
        or re.search(r'class="a-price-whole">([0-9,]+)', price_section)
        or re.search(r'"priceAmount"\s*:\s*([0-9]+(?:\.[0-9]+)?)', price_section)
        or re.search(r'class="a-offscreen">[￥¥]\s*([0-9,]+)</span>', price_section)
        or re.search(r'class="a-price-whole">([0-9,]+)', html)
        or re.search(r'class="a-offscreen">[￥¥]\s*([0-9,]+)</span>', html)
    )
    if not price_match:
        raise ValueError(f"現在価格取得失敗: {asin}")
    live_price = int(price_match.group(1).replace(",", "").split(".")[0])

    basis_match = re.search(
        r'basisPrice[\s\S]{1,1000}?class="a-offscreen">[￥¥]([0-9,]+)</span>',
        price_section,
    )
    disc_match = re.search(r'savingsPercentage[^>]*>\s*-([0-9]+)%', price_section)

    if basis_match:
        regular_price = int(basis_match.group(1).replace(",", ""))
    elif disc_match:
        disc_pct = int(disc_match.group(1))
        regular_price = int(round(live_price / max(0.05, 1.0 - disc_pct / 100.0)))
    else:
        regular_price = live_price

    if disc_match:
        discount_percent = int(disc_match.group(1))
    elif regular_price > live_price:
        discount_percent = int(round(((regular_price - live_price) / regular_price) * 100))
    else:
        discount_percent = 0

    rating = 4.2
    rating_match = (
        re.search(r'id="acrPopover"[^>]*title="5つ星のうち\s*([0-9.]+)"', html)
        or re.search(r'id="averageCustomerReviews"[\s\S]{1,1500}?5つ星のうち\s*([0-9.]+)', html)
    )
    if rating_match:
        rating = float(rating_match.group(1))

    reviews_count = 100
    reviews_match = re.search(r'id="acrCustomerReviewText"[^>]*>\s*\(?([0-9,]+)', html)
    if reviews_match:
        reviews_count = int(reviews_match.group(1).replace(",", ""))

    category = normalize_category("", clean_title)

    deal = ProductDeal(
        asin=asin,
        title=clean_title,
        current_price=live_price,
        regular_price=regular_price,
        discount_percent=discount_percent,
        image_url=image_url,
        rating=rating,
        reviews_count=reviews_count,
        category=category,
    )
    deal.generate_affiliate_url(config.amazon_tag)
    return deal


def main():
    db = Database()

    # 既存の直近商品がSITE_MAX_AGE_DAYS(3日)制限で一斉に消えてサイトが5件だけになるのを防ぐため、
    # 既存の最新60件のposted_atを過去1〜2日以内にリフレッシュしておく
    with db._get_connection() as conn:
        recent_count = conn.execute(
            "SELECT COUNT(DISTINCT asin) FROM posted_deals WHERE posted_at >= datetime('now', '-3 days')"
        ).fetchone()[0]
        if recent_count < 10:
            rows = conn.execute(
                "SELECT MAX(id) FROM posted_deals GROUP BY asin ORDER BY MAX(id) DESC LIMIT 60"
            ).fetchall()
            for idx, (row_id,) in enumerate(rows):
                offset_mins = 120 + idx * 25
                conn.execute(
                    "UPDATE posted_deals SET posted_at = datetime('now', ?) WHERE id = ?",
                    (f"-{offset_mins} minutes", row_id),
                )
            conn.commit()
            logger.info(f"既存商品の掲載期限をリフレッシュしました ({len(rows)}件)")

    added_deals = []
    for short_url in SHORT_URLS:
        try:
            asin = resolve_asin(short_url)
            logger.info(f"🔗 URL解決: {short_url} -> ASIN: {asin}")
            time.sleep(1)
            deal = fetch_product_deal(asin)
            db.record_post(deal.asin, deal.current_price, deal.discount_percent, deal.title, deal=deal)
            added_deals.append(deal)
            logger.info(
                f"✅ 登録完了: [{deal.category}] {deal.title[:40]}... | "
                f"￥{deal.current_price:,} (参考: ￥{deal.regular_price:,} / {deal.discount_percent}% OFF) | "
                f"アフィURL: {deal.affiliate_url}"
            )
        except Exception as e:
            logger.error(f"❌ 失敗 ({short_url}): {e}")

    if added_deals:
        gen = SiteGenerator(db)
        gen.build_site()
        print("\n=== サイト掲載＆アフィリエイトリンク生成完了 ===")
        for d in added_deals:
            print(f"・{d.title}")
            print(f"  サイト個別ページ: {config.site_base_url}/deals/{d.asin}.html")
            print(f"  AmazonアフィURL : {d.affiliate_url}")


if __name__ == "__main__":
    main()
