import os
import re
import json
import csv
import time
import base64
import statistics
from datetime import datetime, timedelta
from pathlib import Path
from PIL import Image
import requests
from google import genai
from google.genai import types

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
IMGBB_API_KEY = os.getenv("IMGBB_API_KEY")
EBAY_CATEGORY_ID = "9886"
DEFAULT_START_PRICE = "39.99"

EBAY_OAUTH_TOKEN = os.getenv("EBAY_OAUTH_TOKEN", "").strip()
SEARCHAPI_KEY = os.getenv("SEARCHAPI_KEY", "").strip()
SCRAPERAPI_KEY = os.getenv("SCRAPERAPI_KEY", "").strip()

SCHEDULE_DELTAS = {
    "instant": None,
    "1d": timedelta(days=1),
    "3d": timedelta(days=3),
    "1w": timedelta(weeks=1),
    "2w": timedelta(weeks=2),
    "4w": timedelta(weeks=4),
}

PRICING_MODES = {"low", "mid", "high"}

client = genai.Client(api_key=GEMINI_API_KEY)


def sanitize_path_component(text):
    if not text:
        return "Uncategorised"
    cleaned = re.sub(r'[\\/:*?"<>|]', " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip(". ")
    return cleaned if cleaned else "Uncategorised"


def upload_to_imgbb(image_path, log_callback=None, max_retries=3):
    if not IMGBB_API_KEY:
        if log_callback:
            log_callback("[IMGBB ERROR] IMGBB_API_KEY environment variable is not set.")
        return None
    try:
        temp_jpg = f"{image_path}.imgbb.jpg"
        with Image.open(image_path) as img:
            img = img.convert("RGB")
            img.thumbnail((1600, 1600))
            img.save(temp_jpg, format="JPEG", quality=85, optimize=True)

        with open(temp_jpg, "rb") as file:
            encoded_string = base64.b64encode(file.read()).decode("utf-8")

        try:
            os.remove(temp_jpg)
        except OSError:
            pass

        payload = {
            "key": IMGBB_API_KEY,
            "image": encoded_string,
            "name": Path(image_path).stem + ".jpg",
        }
        for attempt in range(1, max_retries + 1):
            try:
                response = requests.post("https://api.imgbb.com/1/upload", data=payload, timeout=45)
                data = response.json()
                url = data.get("data", {}).get("url") if data.get("success") else None
                if url:
                    return url
                if log_callback:
                    log_callback(f"[IMGBB RETRY {attempt}/{max_retries}] Bad response for {os.path.basename(image_path)}: {data}")
            except Exception as e:
                if log_callback:
                    log_callback(f"[IMGBB RETRY {attempt}/{max_retries}] on {os.path.basename(image_path)}: {e}")
            time.sleep(1.5 * attempt)
    except Exception as e:
        if log_callback:
            log_callback(f"[IMGBB EXCEPTION] on {os.path.basename(image_path)}: {e}")
    return None


def get_sorted_images(directory):
    if not os.path.exists(directory):
        return []
    valid_extensions = (".jpg", ".jpeg", ".png", ".webp")
    files = [f for f in os.listdir(directory) if f.lower().endswith(valid_extensions)]
    files.sort()
    return [os.path.join(directory, f) for f in files]


def resize_image_for_api(image_path, max_dim=1024):
    img = Image.open(image_path)
    img.thumbnail((max_dim, max_dim))
    return img


def resize_image_for_sku(image_path, max_dim=1600):
    img = Image.open(image_path)
    img.thumbnail((max_dim, max_dim))
    return img


def clean_json_response(text):
    if text is None:
        return "{}"
    text = text.strip()
    if text.startswith("```json"):
        text = text[7:]
    if text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def normalize_sku(raw_sku):
    if not raw_sku:
        return ""
    cleaned = raw_sku.strip().upper()
    cleaned = re.sub(r"^[1IL][-_\s]*40$", "I40", cleaned)
    if cleaned in ["140", "I40", "1-40", "I-40", "L40", "L-40"]:
        return "I40"
    return cleaned


def check_sku_marker(image_path):
    img = resize_image_for_sku(image_path)
    prompt = """
    You are an vision inspector checking photos for SKU end-marker cards in automotive breaker inventory.

    A SKU marker card photo is any photo where the PRIMARY SUBJECT is a white paper label/card containing an inventory SKU code (such as I25, I40, G50, E6, A12, 140).
    The label card may be laying on a car part, plastic trim, workbench, or floor.

    RULES:
1. If the photo is focused on a white SKU marker card/tag, return "is_sku": true.
2. If the photo is showing an automotive part for sale (e.g. air box, steering tank, door), return "is_sku": false.
3. Extract the alphanumeric code written on the card. If the code reads '140', '1-40', 'L40', or 'I40', normalize it to 'I40'.

    Return JSON strictly as: {"is_sku": true/false, "sku_code": "EXTRACTED_CODE_OR_EMPTY"}
    """
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=[img, prompt],
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.0),
    )
    try:
        data = json.loads(clean_json_response(response.text))
        is_sku = data.get("is_sku", False)
        code = normalize_sku(data.get("sku_code", ""))
        return is_sku, code
    except json.JSONDecodeError:
        return False, ""


def evaluate_photo_group(image_paths, sku_code, brand, locked_model=None, locked_engine=None):
    images = [resize_image_for_api(p) for p in image_paths]

    lock_instructions = [f"BRAND is contextually locked to: '{brand}'."]
    if locked_model:
        lock_instructions.append(f"MODEL is explicitly locked to: '{locked_model}'.")
    if locked_engine:
        lock_instructions.append(f"ENGINE is explicitly locked to: '{locked_engine}'.")

    lock_str = " ".join(lock_instructions)

    if locked_engine:
        title_format = f"{brand} {locked_model or ''} {locked_engine} [Part Name] [OEM Part Number if clear]"
        title_rule = (
            "Include the locked engine variant. Keep titles natural, concise, and buyer-searchable for UK eBay. "
            "Do NOT add filler words like 'Bare Core', 'Genuine OEM', 'Tested', 'Working', or redundant chassis codes unless needed."
        )
    else:
        title_format = f"{brand} {locked_model or ''} [Part Name] [OEM Part Number if clear]"
        title_rule = (
            "CRITICAL: Do NOT include engine sizes, engine codes, or fuel types in the title. "
            "Keep titles clean, natural, and buyer-searchable for UK eBay. "
            "Do NOT add filler words like 'Bare Core', 'Genuine OEM', 'Tested', 'Working', or 'Front/Rear' unless the part is specifically left/right/front/rear."
        )

    prompt = (
        f"You are an automotive parts SEO specialist creating clean, high-converting UK eBay titles for used car parts.\n"
        f"{lock_str}\n\n"
        f"Task:\n"
        f"1. Generate a clean, high-intent eBay title following: {title_format}\n"
        f"   {title_rule}\n"
        f"   Avoid awkward phrasing or keyword stuffing. Put the most searched terms first.\n"
        f"2. Extract item specifics:\n"
        f"   - Brand: MUST match '{brand}'.\n"
        f"   - Manufacturer Part Number: Check photos carefully for a clear stamped/printed/molded part number. If not clearly legible, return \"Does not apply\".\n"
        f"   - Classic Car Part: Return \"Yes\" if the locked vehicle model generation is pre-2002, otherwise \"No\".\n\n"
        f"Return JSON strictly as:\n"
        f'{{"vehicle_model": "...", "ebay_title": "...", "brand": "{brand}", "mpn": "...", "classic_car_part": "Yes or No"}}'
    )

    config = types.GenerateContentConfig(temperature=0.1, tools=[{"google_search": {}}])
    try:
        response = client.models.generate_content(model=MODEL_NAME, contents=[*images, prompt], config=config)
        return json.loads(clean_json_response(response.text))
    except Exception:
        fallback_parts = [p for p in [brand, locked_model, locked_engine, "Auto Part"] if p]
        return {
            "vehicle_model": locked_model or "Uncategorised",
            "ebay_title": " ".join(fallback_parts),
            "brand": brand,
            "mpn": "Does not apply",
            "classic_car_part": "No",
        }


def resolve_shipping_profile_name(shipping_policy: str) -> str:
    cleaned = (shipping_policy or "").strip()
    if not cleaned or cleaned == "GSP_AUTO":
        return "Automated Policy"
    return cleaned


def compute_schedule_time(schedule_delay: str) -> str:
    key = (schedule_delay or "2w").strip().lower()
    if key == "instant":
        return ""
    delta = SCHEDULE_DELTAS.get(key, timedelta(weeks=2))
    return (datetime.now() + delta).strftime("%Y-%m-%d %H:%M:%S")


def normalize_pricing_mode(pricing_mode: str | None) -> str:
    cleaned = (pricing_mode or "mid").strip().lower()
    if cleaned in {"lowest", "low", "cheap", "fast"}:
        return "low"
    if cleaned in {"highest", "high", "top", "max", "premium"}:
        return "high"
    return "mid"


def _build_comp_query(brand: str, model: str | None, engine: str | None, title: str, mpn: str) -> str:
    clean_mpn = (mpn or "").strip()
    if clean_mpn and clean_mpn.lower() not in {"does not apply", "n/a", "none", "unknown", ""}:
        return clean_mpn

    cleaned_title = re.sub(r"\s*-\s*[A-Z0-9]{1,8}\s*$", "", (title or ""), flags=re.IGNORECASE)
    for token in [brand or "", model or "", engine or ""]:
        if token.strip():
            cleaned_title = re.sub(re.escape(token.strip()), " ", cleaned_title, flags=re.IGNORECASE)

    part_keywords = " ".join(re.findall(r"[A-Za-z0-9]+", cleaned_title))[:45].strip()
    parts = [p for p in [brand, model, engine if engine else None, part_keywords] if p and p.strip()]
    return " ".join(parts).strip()


def _fetch_ebay_browse_gbp_prices(query: str, limit: int = 25) -> list[float]:
    if not EBAY_OAUTH_TOKEN or not query:
        return []
    url = "[https://api.ebay.com/buy/browse/v1/item_summary/search](https://api.ebay.com/buy/browse/v1/item_summary/search)"
    headers = {
        "Authorization": f"Bearer {EBAY_OAUTH_TOKEN}",
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB",
    }
    params = {
        "q": query,
        "limit": str(limit),
        "filter": "conditionIds:{3000|4000|5000},priceCurrency:{GBP}",
    }
    resp = requests.get(url, headers=headers, params=params, timeout=15)
    resp.raise_for_status()
    payload = resp.json()
    prices = []
    for item in payload.get("itemSummaries", []) or []:
        price_obj = item.get("price") or {}
        if (price_obj.get("currency") or "GBP").upper() != "GBP":
            continue
        title = (item.get("title") or "").lower()
        if any(bad in title for bad in ("bundle", "job lot", "for parts", "spares or repair", "faulty", "broken")):
            continue
        try:
            val = float(price_obj["value"])
            if 5.0 <= val <= 2500.0:
                prices.append(val)
        except (KeyError, TypeError, ValueError):
            continue
    return prices


def _fetch_external_uk_comp_prices(query: str) -> list[float]:
    if not query:
        return []
    prices: list[float] = []

    if SEARCHAPI_KEY:
        resp = requests.get(
            "[https://www.searchapi.io/api/v1/search](https://www.searchapi.io/api/v1/search)",
            params={
                "engine": "ebay_search",
                "api_key": SEARCHAPI_KEY,
                "q": query,
                "condition": "used_good,used_very_good,pre_owned_fair,pre_owned_excellent",
                "num": "60",
            },
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        for row in data.get("organic_results", []) or []:
            title = (row.get("title") or "").lower()
            if any(bad in title for bad in ("bundle", "job lot", "for parts", "spares or repair", "faulty", "broken")):
                continue
            price_info = row.get("price")
            raw_val = None
            if isinstance(price_info, dict):
                raw_val = price_info.get("extracted_value") or price_info.get("value")
            elif isinstance(price_info, (int, float)):
                raw_val = price_info
            elif isinstance(price_info, str):
                match = re.search(r"£?\s*([0-9]+(?:\.[0-9]{1,2})?)", price_info.replace(",", ""))
                if match:
                    raw_val = match.group(1)
            try:
                val = float(raw_val)
                if 5.0 <= val <= 2500.0:
                    prices.append(val)
            except (TypeError, ValueError):
                continue
        if prices:
            return prices

    if SCRAPERAPI_KEY:
        ebay_url = f"[https://www.ebay.co.uk/sch/i.html?_nkw=](https://www.ebay.co.uk/sch/i.html?_nkw=){requests.utils.quote(query)}&LH_ItemCondition=3000"
        resp = requests.get(
            "[https://api.scraperapi.com/](https://api.scraperapi.com/)",
            params={"api_key": SCRAPERAPI_KEY, "url": ebay_url},
            timeout=25,
        )
        resp.raise_for_status()
        html = resp.text
        for m in re.finditer(r"£\s*([0-9]{1,4}(?:\.[0-9]{2})?)", html):
            try:
                val = float(m.group(1))
                if 5.0 <= val <= 2500.0:
                    prices.append(val)
            except ValueError:
                continue

    return prices


def _fetch_gemini_uk_comp_prices(brand: str, model: str | None, engine: str | None, title: str, mpn: str) -> list[float]:
    query = _build_comp_query(brand, model, engine, title, mpn)
    if not query:
        return []

    prompt = (
        f"Search current UK automotive listings (GBP / ebay.co.uk) for used part: '{query}'.\n"
        f"Return up to 10 realistic used UK listing prices in GBP (numbers only, e.g. [24.99, 35.00, 49.99]) "
        f"for this specific part and vehicle model. Exclude brand-new prices, bulk lots, and broken/spares-only items.\n"
        f'Respond strictly as JSON: {{"prices": [number, ...]}}'
    )
    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[prompt],
            config=types.GenerateContentConfig(temperature=0.1, tools=[{"google_search": {}}]),
        )
        data = json.loads(clean_json_response(response.text))
        raw_list = data.get("prices") or []
        prices: list[float] = []
        for entry in raw_list:
            try:
                val = float(str(entry).replace("£", "").replace(",", "").strip())
                if 5.0 <= val <= 2500.0:
                    prices.append(val)
            except (TypeError, ValueError):
                continue
        return prices
    except Exception:
        return []


def _format_99_price(raw_val: float) -> str:
    clamped = max(9.99, min(999.99, raw_val))
    pounds = max(9, int(round(clamped)) - 1) if clamped % 1 < 0.5 else int(round(clamped))
    return f"{pounds}.99"


def _compute_tier_price(prices: list[float], pricing_mode: str = "mid") -> str | None:
    if not prices:
        return None
    sorted_p = sorted(prices)
    if len(sorted_p) >= 6:
        trim = max(1, len(sorted_p) // 10)
        pool = sorted_p[trim:-trim]
    else:
        pool = sorted_p
    pool = pool or sorted_p

    mode = normalize_pricing_mode(pricing_mode)
    if mode == "low":
        idx = max(0, (len(pool) - 1) // 4)
        target = pool[idx]
    elif mode == "high":
        idx = min(len(pool) - 1, (3 * (len(pool) - 1)) // 4)
        target = pool[idx]
    else:
        target = statistics.median(pool)

    return _format_99_price(float(target))


def estimate_auto_price(
    auto_pricing: bool,
    brand: str,
    model: str | None,
    engine: str | None,
    title: str,
    mpn: str,
    pricing_mode: str = "mid",
    cache: dict[str, str] | None = None,
    log_callback=None,
) -> str:
    log = log_callback or (lambda msg: None)
    if not auto_pricing:
        return DEFAULT_START_PRICE

    mode = normalize_pricing_mode(pricing_mode)
    query = _build_comp_query(brand, model, engine, title, mpn)
    if not query:
        log(f"   [AUTO PRICE FALLBACK] Empty query; defaulting to £{DEFAULT_START_PRICE}")
        return DEFAULT_START_PRICE

    cache_key = f"{mode}:{query.lower()}"
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    try:
        prices = _fetch_ebay_browse_gbp_prices(query)
        source_label = "eBay Browse API"
        if not prices:
            prices = _fetch_external_uk_comp_prices(query)
            source_label = "Search/Scraper API"
        if not prices:
            prices = _fetch_gemini_uk_comp_prices(brand, model, engine, title, mpn)
            source_label = "Gemini Search"

        estimated = _compute_tier_price(prices, pricing_mode=mode)
        if estimated:
            log(f"   [AUTO PRICE] ({source_label} | mode={mode}) Query '{query}' -> £{estimated} (from {len(prices)} comps)")
            if cache is not None:
                cache[cache_key] = estimated
            return estimated

        log(f"   [AUTO PRICE FALLBACK] No UK comps found for '{query}'; defaulting to £{DEFAULT_START_PRICE}")
    except Exception as exc:
        log(f"   [AUTO PRICE FALLBACK] Query '{query}' error ({exc}); defaulting to £{DEFAULT_START_PRICE}")

    if cache is not None:
        cache[cache_key] = DEFAULT_START_PRICE
    return DEFAULT_START_PRICE


def _emit_progress(progress_callback, percent: int, stage: str, completed: int, total: int):
    if not progress_callback:
        return
    try:
        progress_callback(
            max(0, min(100, int(percent))),
            stage,
            max(0, int(completed)),
            max(0, int(total)),
        )
    except Exception:
        pass


def run_batch(
    input_dir,
    output_csv,
    make,
    model,
    engine=None,
    business_name="",
    shipping_policy="GSP_AUTO",
    schedule_delay="2w",
    auto_pricing=False,
    pricing_mode="mid",
    log_callback=None,
    progress_callback=None,
):
    log = log_callback or (lambda msg: None)
    images = get_sorted_images(str(input_dir))
    if not images:
        raise ValueError("No images found in input folder.")

    active_brand = (make or "Land Rover").strip()
    locked_model = (model or "").strip() or None
    locked_engine = (engine or "").strip() or None
    brand_label = (business_name or "").strip() or "MSR Inventory"
    shipping_profile_name = resolve_shipping_profile_name(shipping_policy)
    schedule_time_value = compute_schedule_time(schedule_delay)
    use_auto_pricing = bool(auto_pricing)
    active_pricing_mode = normalize_pricing_mode(pricing_mode)
    price_cache: dict[str, str] = {}

    total_images = len(images)
    log(f"[INFO] Scanning {total_images} photos for SKU end-markers...")
    _emit_progress(progress_callback, 2, f"Scanning SKU markers (0/{total_images})...", 0, total_images)

    sets = []
    current_set = []
    for img_idx, img_path in enumerate(images, start=1):
        filename = os.path.basename(img_path)
        is_sku, sku_code = check_sku_marker(img_path)
        current_set.append(img_path)

        if is_sku:
            log(f"   --> [SKU CARD DETECTED] {filename} | Code: {sku_code if sku_code else 'NOSKU'}")
            sets.append((current_set, sku_code if sku_code else "NOSKU"))
            current_set = []
        else:
            log(f"   [PART PHOTO] {filename}")

        scan_pct = 2 + int((img_idx / max(1, total_images)) * 28)
        _emit_progress(
            progress_callback,
            scan_pct,
            f"Scanning SKU markers ({img_idx}/{total_images})...",
            img_idx,
            total_images,
        )

    if current_set:
        log("   --> [INFO] Final photos without end card grouped into set.")
        sets.append((current_set, "NOSKU"))

    total_sets = len(sets)
    log(f"[SUCCESS] Grouped into {total_sets} part sets. Uploading photos and generating eBay CSV...")
    _emit_progress(progress_callback, 30, f"Grouped into {total_sets} part sets...", 0, total_sets)

    out_csv_path = Path(output_csv)
    out_csv_path.parent.mkdir(parents=True, exist_ok=True)

    action_col = "*Action(SiteID=UK|Country=GB|Currency=GBP|Version=1193|CC=UTF-8)"

    with open(out_csv_path, mode="w", newline="", encoding="utf-8-sig") as csv_file:
        csv_file.write("Info,Version=1.0.0,Template=fx_category_template_EBAY_GB\n")

        fieldnames = [
            action_col,
            "CustomLabel",
            "*Category",
            "*Title",
            "*ConditionID",
            "PicURL",
            "*Description",
            "*Format",
            "*Duration",
            "*Quantity",
            "StartPrice",
            "*Location",
            "ShippingProfileName",
            "*DispatchTimeMax",
            "*C:Brand",
            "*C:Manufacturer Part Number",
            "C:Classic Car Part",
            "ScheduleTime",
        ]
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()

        set_span = 70.0 / max(1, total_sets)

        for idx, (photo_group, sku) in enumerate(sets, start=1):
            base_pct = 30.0 + ((idx - 1) * set_span)
            log(f"--- Processing Set {idx} of {total_sets} [SKU: {sku}] ---")
            _emit_progress(
                progress_callback,
                int(base_pct),
                f"Identifying part {idx}/{total_sets} [SKU: {sku}]...",
                idx - 1,
                total_sets,
            )

            meta = evaluate_photo_group(
                photo_group,
                sku,
                brand=active_brand,
                locked_model=locked_model,
                locked_engine=locked_engine,
            )

            raw_title = meta.get("ebay_title", "Auto Part")
            clean_title = sanitize_path_component(raw_title)

            if sku != "NOSKU":
                clean_title = re.sub(rf"\s*-\s*{re.escape(sku)}\s*$", "", clean_title, flags=re.IGNORECASE).strip()

            suffix = f" - {sku}" if sku != "NOSKU" else ""
            max_core_len = 80 - len(suffix)
            if len(clean_title) > max_core_len:
                clean_title = clean_title[:max_core_len].strip()
            final_ebay_title = f"{clean_title}{suffix}"

            brand_val = meta.get("brand", active_brand)
            mpn = meta.get("mpn", "Does not apply")
            classic_part = meta.get("classic_car_part", "No")

            _emit_progress(
                progress_callback,
                int(base_pct + set_span * 0.25),
                f"Pricing part {idx}/{total_sets}...",
                idx - 1,
                total_sets,
            )

            start_price = estimate_auto_price(
                auto_pricing=use_auto_pricing,
                brand=active_brand,
                model=locked_model,
                engine=locked_engine,
                title=final_ebay_title,
                mpn=mpn,
                pricing_mode=active_pricing_mode,
                cache=price_cache,
                log_callback=log,
            )

            description_html = f"""
            <u><b>{brand_label}</b></u><br><br>
            <ul>
                <li><b>Testing:</b> Fully tested and verified operational prior to removal.</li>
                <li><b>Condition Notes:</b> Pre-owned original part. Shows standard signs of operational wear such as minor surface marks, cosmetic patina, or mounting point marks, but remains in full working order.</li>
                <li><b>Photos:</b> Please inspect all high-resolution listing photos carefully. The item shown in the images is the exact item you will receive (or an item in identical cosmetic and operational condition).</li>
            </ul>
            <br><b>Dispatch &amp; Shipping</b><br><br>
            <ul>
                <li><b>Dispatch Time:</b> Same day or next business day dispatch.</li>
                <li><b>Delivery:</b> Sent via tracked courier service (Standard / Express options available at checkout).</li>
                <li><b>Packaging:</b> Securely packaged to ensure safe transport.</li>
                <li><b>Collection:</b> Free collection in person available by prior arrangement.</li>
            </ul>
            <br><b>Returns &amp; Support</b><br><br>
            <ul>
                <li><b>Returns:</b> Returns accepted in accordance with eBay policies. Returned items must be in their original condition as dispatched, with security markings intact.</li>
                <li><b>Questions:</b> Contact us directly through eBay messaging for fast assistance with technical queries.</li>
            </ul>
            <br><b>About {brand_label}</b><br><br>
            We are an automotive used parts supplier carrying an extensive inventory of genuine OEM parts across a wide range of models. Browse our eBay store for additional components or send us a message if you require a specific part not currently listed.
            """

            pic_urls = []
            group_len = max(1, len(photo_group))
            for p_idx, p_path in enumerate(photo_group, start=1):
                log(f"   Uploading {os.path.basename(p_path)}...")
                upload_pct = base_pct + set_span * (0.35 + 0.60 * (p_idx / group_len))
                _emit_progress(
                    progress_callback,
                    int(upload_pct),
                    f"Uploading photo {p_idx}/{len(photo_group)} for set {idx}/{total_sets}...",
                    idx - 1,
                    total_sets,
                )
                direct_url = upload_to_imgbb(p_path, log_callback=log)
                if direct_url:
                    pic_urls.append(direct_url)
                else:
                    log(f"   [WARNING] Image upload failed for {os.path.basename(p_path)}")

            writer.writerow({
                action_col: "Add",
                "CustomLabel": sku if sku != "NOSKU" else "",
                "*Category": EBAY_CATEGORY_ID,
                "*Title": final_ebay_title,
                "*ConditionID": "3000",
                "PicURL": "|".join(pic_urls),
                "*Description": description_html.strip(),
                "*Format": "FixedPrice",
                "*Duration": "GTC",
                "*Quantity": "1",
                "StartPrice": start_price,
                "*Location": "Mansfield",
                "ShippingProfileName": shipping_profile_name,
                "*DispatchTimeMax": "1",
                "*C:Brand": brand_val,
                "*C:Manufacturer Part Number": mpn,
                "C:Classic Car Part": classic_part,
                "ScheduleTime": schedule_time_value,
            })

            _emit_progress(
                progress_callback,
                int(30.0 + (idx * set_span)),
                f"Completed part {idx}/{total_sets}...",
                idx,
                total_sets,
            )

    _emit_progress(progress_callback, 100, "CSV ready for download.", total_sets, total_sets)
    return str(out_csv_path), total_sets
