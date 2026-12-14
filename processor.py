import os
import re
import json
import csv
import time
import base64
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

SCHEDULE_DELTAS = {
    "instant": None,
    "1d": timedelta(days=1),
    "3d": timedelta(days=3),
    "1w": timedelta(weeks=1),
    "2w": timedelta(weeks=2),
    "4w": timedelta(weeks=4),
}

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

    prompt = f"""
    You are an automotive parts SEO specialist creating clean, high-converting UK eBay titles for used car parts.
    {lock_str}

    Task:
    1. Generate a clean, high-intent eBay title following: {title_format}
       {title_rule}
       Avoid awkward phrasing or keyword stuffing. Put the most searched terms first.
    2. Extract item specifics:
       - Brand: MUST match '{brand}'.
       - Manufacturer Part Number: Check photos carefully for a clear stamped/printed/molded part number. If not clearly legible, return "Does not apply".
       - Classic Car Part: Return "Yes" if the locked vehicle model generation is pre-2002, otherwise "No".

    Return JSON strictly as:
    {{
      "vehicle_model": "...",
      "ebay_title": "...",
      "brand": "{brand}",
      "mpn": "...",
      "classic_car_part": "Yes" or "No"
    }}
    """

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
    log_callback=None,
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
    _ = bool(auto_pricing)  # Placeholder flag for upcoming automated pricing rules

    log(f"[INFO] Scanning {len(images)} photos for SKU end-markers...")
    sets = []
    current_set = []
    for img_path in images:
        filename = os.path.basename(img_path)
        is_sku, sku_code = check_sku_marker(img_path)
        current_set.append(img_path)

        if is_sku:
            log(f"   --> [SKU CARD DETECTED] {filename} | Code: {sku_code if sku_code else 'NOSKU'}")
            sets.append((current_set, sku_code if sku_code else "NOSKU"))
            current_set = []
        else:
            log(f"   [PART PHOTO] {filename}")

    if current_set:
        log("   --> [INFO] Final photos without end card grouped into set.")
        sets.append((current_set, "NOSKU"))

    total_sets = len(sets)
    log(f"[SUCCESS] Grouped into {total_sets} part sets. Uploading to ImgBB and generating eBay CSV...")

    out_csv_path = Path(output_csv)
    out_csv_path.parent.mkdir(parents=True, exist_ok=True)

    with open(out_csv_path, mode="w", newline="", encoding="utf-8-sig") as csv_file:
        csv_file.write("Info,Version=1.0.0,Template=fx_category_template_EBAY_GB\n")

        fieldnames = [
            "*Action(SiteID=UK|Country=GB|Currency
