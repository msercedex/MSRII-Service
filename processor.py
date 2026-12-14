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
    _ = bool(auto_pricing)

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
    log(f"[SUCCESS] Grouped into {total_sets} part sets. Uploading photos and generating eBay CSV...")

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

        for idx, (photo_group, sku) in enumerate(sets, start=1):
            log(f"--- Processing Set {idx} of {total_sets} [SKU: {sku}] ---")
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
            for p_path in photo_group:
                log(f"   Uploading {os.path.basename(p_path)}...")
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
                "StartPrice": "29.99",
                "*Location": "Mansfield",
                "ShippingProfileName": shipping_profile_name,
                "*DispatchTimeMax": "1",
                "*C:Brand": brand_val,
                "*C:Manufacturer Part Number": mpn,
                "C:Classic Car Part": classic_part,
                "ScheduleTime": schedule_time_value,
            })

    return str(out_csv_path)
