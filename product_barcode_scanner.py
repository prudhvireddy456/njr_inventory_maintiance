import argparse
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import zxingcpp
except ImportError:
    zxingcpp = None

OPEN_FOOD_FACTS_FIELDS = (
    "product_name,brands,categories,quantity,image_url,nutrition_grades"
)
OPEN_FOOD_FACTS_USER_AGENT = os.environ.get(
    "OPENFOODFACTS_USER_AGENT", "ProductBarcodeScanner/1.0 (local use)"
)
LOOKUP_INTERVAL_SECONDS = 4.1
UPCITEMDB_LOOKUP_INTERVAL_SECONDS = 10.1
_last_lookup_at = 0.0
_last_upcitemdb_lookup_at = 0.0
RETAIL_BARCODE_LENGTHS = {
    "EAN8": 8,
    "UPCE": 8,
    "UPCA": 12,
    "EAN13": 13,
    "ITF14": 14,
}


class ProductLookupError(RuntimeError):
    pass


def product_from_barcode(value, barcode_format):
    format_name = getattr(barcode_format, "name", str(barcode_format))
    return {"barcode": value, "format": format_name}


def lookup_open_food_facts(barcode):
    global _last_lookup_at

    wait_seconds = LOOKUP_INTERVAL_SECONDS - (time.monotonic() - _last_lookup_at)
    if wait_seconds > 0:
        time.sleep(wait_seconds)

    url = (
        f"https://world.openfoodfacts.org/api/v3/product/{quote(barcode, safe='')}"
        f"?fields=code,{OPEN_FOOD_FACTS_FIELDS}"
    )
    request = Request(url, headers={"User-Agent": OPEN_FOOD_FACTS_USER_AGENT})
    try:
        with urlopen(request, timeout=10) as response:
            data = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise ProductLookupError(
            f"Open Food Facts returned HTTP {error.code} {error.reason} "
            f"for barcode {barcode}"
        ) from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise ProductLookupError(
            f"Open Food Facts lookup failed for barcode {barcode}: {error}"
        ) from error
    finally:
        _last_lookup_at = time.monotonic()

    if not isinstance(data, dict):
        raise ProductLookupError("Open Food Facts returned an invalid response.")

    product = data.get("product")
    if data.get("status") != "success" or not isinstance(product, dict):
        return None

    details = {
        field: product[field]
        for field in (
            "product_name",
            "brands",
            "categories",
            "quantity",
            "image_url",
            "nutrition_grades",
        )
        if product.get(field)
    }
    return details or None


def lookup_upcitemdb(barcode):
    global _last_upcitemdb_lookup_at

    wait_seconds = UPCITEMDB_LOOKUP_INTERVAL_SECONDS - (
        time.monotonic() - _last_upcitemdb_lookup_at
    )
    if wait_seconds > 0:
        time.sleep(wait_seconds)

    url = (
        "https://api.upcitemdb.com/prod/trial/lookup"
        f"?upc={quote(barcode, safe='')}"
    )
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "ProductBarcodeScanner/1.0",
        },
    )
    try:
        with urlopen(request, timeout=10) as response:
            data = json.load(response)
    except HTTPError as error:
        raise ProductLookupError(
            f"UPCitemdb returned HTTP {error.code} {error.reason} "
            f"for barcode {barcode}"
        ) from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise ProductLookupError(
            f"UPCitemdb lookup failed for barcode {barcode}: {error}"
        ) from error
    finally:
        _last_upcitemdb_lookup_at = time.monotonic()

    if not isinstance(data, dict) or data.get("code") != "OK":
        response_code = data.get("code") if isinstance(data, dict) else "invalid"
        raise ProductLookupError(f"UPCitemdb returned response code {response_code}.")

    items = data.get("items")
    if not isinstance(items, list):
        raise ProductLookupError("UPCitemdb returned an invalid items list.")
    if not items or not isinstance(items[0], dict):
        return None

    item = items[0]
    details = {
        key: value
        for key, value in {
            "product_name": item.get("title"),
            "brands": item.get("brand"),
            "categories": item.get("category"),
            "quantity": item.get("size"),
            "description": item.get("description"),
        }.items()
        if value
    }
    images = item.get("images")
    if isinstance(images, list) and images:
        details["image_url"] = images[0]
    return details or None


def lookup_product_details(barcode):
    errors = []
    try:
        details = lookup_open_food_facts(barcode)
    except ProductLookupError as error:
        errors.append(str(error))
    else:
        if details:
            return details, "Open Food Facts", errors

    try:
        details = lookup_upcitemdb(barcode)
    except ProductLookupError as error:
        errors.append(str(error))
    else:
        if details:
            return details, "UPCitemdb", errors

    return None, None, errors


def lookup_products(products):
    errors = []
    for product in products:
        expected_length = RETAIL_BARCODE_LENGTHS.get(product.get("format"))
        barcode = product.get("barcode", "")
        if (
            expected_length is None
            or not barcode.isdigit()
            or len(barcode) != expected_length
        ):
            product["lookup_status"] = "unsupported_format"
            product.pop("lookup_error", None)
            continue

        details, source, errors_for_product = lookup_product_details(barcode)
        if details:
            product.pop("lookup_error", None)
            product["lookup_source"] = source
            product["lookup_status"] = "found"
            product["details"] = details
        elif errors_for_product:
            error = "; ".join(errors_for_product)
            product["lookup_source"] = "Open Food Facts + UPCitemdb"
            product["lookup_status"] = "error"
            product["lookup_error"] = error
            errors.append(error)
        else:
            product.pop("lookup_error", None)
            product["lookup_source"] = "Open Food Facts + UPCitemdb"
            product["lookup_status"] = "not_found"
    return errors


def load_products(path):
    if not path.exists():
        return []

    with path.open("r", encoding="utf-8") as products_file:
        products = json.load(products_file)
    if not isinstance(products, list) or any(
        not isinstance(product, dict)
        or not isinstance(product.get("barcode"), str)
        or not isinstance(product.get("format"), str)
        for product in products
    ):
        raise ValueError(f"{path} must contain a JSON list of scanned barcodes.")
    return products


def add_barcodes(products, detected_barcodes):
    existing_codes = {
        (product["barcode"], product["format"]) for product in products
    }
    added = []
    for product in detected_barcodes:
        key = (product["barcode"], product["format"])
        if not product["barcode"] or key in existing_codes:
            continue
        products.append(product)
        added.append(product)
        existing_codes.add(key)
    return added


def save_products(path, products):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as products_file:
        json.dump(products, products_file, indent=2, ensure_ascii=False)
        products_file.write("\n")


def require_opencv():
    if cv2 is None:
        raise RuntimeError(
            "OpenCV is required for local camera/image scanning. "
            "Install the desktop scanner requirements."
        )


def require_scanner_libraries():
    require_opencv()
    if zxingcpp is None:
        raise RuntimeError(
            "zxing-cpp is required for local camera/image barcode decoding."
        )


def decode_frame(frame):
    require_scanner_libraries()
    for candidate in frame_variants(frame):
        decoded = [
            product_from_barcode(result.text, result.format)
            for result in zxingcpp.read_barcodes(candidate)
            if result.text
            and result.format.name in RETAIL_BARCODE_LENGTHS
            and result.text.isdigit()
            and len(result.text) == RETAIL_BARCODE_LENGTHS[result.format.name]
        ]
        if decoded:
            return decoded
    return []


def camera_result_frame(frame, product, lookup_error=None):
    require_opencv()
    display = frame.copy()
    details = product.get("details", {})
    product_name = details.get("product_name") or "Name unavailable"
    lines = [
        "BARCODE SCANNED",
        f"Name: {product_name}",
        f"Code: {product['barcode']}",
    ]
    if details.get("brands"):
        lines.append(f"Brand: {details['brands']}")
    if lookup_error:
        lines.append("Lookup failed; see terminal for details")
    elif product.get("lookup_status") == "not_found":
        lines.append("Not listed in Open Food Facts")

    panel_height = 30 + 28 * len(lines)
    overlay = display.copy()
    cv2.rectangle(
        overlay,
        (0, 0),
        (display.shape[1], min(panel_height, display.shape[0])),
        (0, 0, 0),
        -1,
    )
    cv2.addWeighted(overlay, 0.75, display, 0.25, 0, display)

    for index, line in enumerate(lines):
        cv2.putText(
            display,
            line,
            (16, 28 + index * 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (255, 255, 255),
            2,
        )
    return display


def frame_variants(frame):
    require_opencv()
    yield frame

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    yield gray

    enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    yield enhanced

    height, width = enhanced.shape
    roi = enhanced[
        int(height * 0.15):int(height * 0.85),
        int(width * 0.05):int(width * 0.95),
    ]
    yield roi

    upscaled = cv2.resize(
        roi,
        None,
        fx=2.0,
        fy=2.0,
        interpolation=cv2.INTER_CUBIC,
    )
    yield upscaled

    if min(enhanced.shape[:2]) >= 31:
        thresholded = cv2.adaptiveThreshold(
            enhanced,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            31,
            5,
        )
        yield thresholded


def scan_image(image_path):
    require_opencv()
    image = cv2.imread(str(image_path))
    if image is None:
        raise ValueError(f"Could not read image: {image_path}")
    return decode_frame(image)


def scan_camera(
    camera_index,
    products,
    output_path,
    lookup,
    backend=None,
    fourcc="default",
):
    require_scanner_libraries()
    camera = cv2.VideoCapture(
        camera_index,
        cv2.CAP_ANY if backend is None else backend,
    )
    if not camera.isOpened():
        camera.release()
        raise RuntimeError(f"Could not open camera {camera_index}.")

    try:
        print(f"Camera backend: {camera.getBackendName()}")
        if not camera.set(cv2.CAP_PROP_CONVERT_RGB, 1):
            print("Warning: camera backend did not accept RGB conversion setting.")
        if fourcc != "default":
            requested_fourcc = fourcc.upper()
            accepted = camera.set(
                cv2.CAP_PROP_FOURCC,
                cv2.VideoWriter_fourcc(*requested_fourcc),
            )
            if accepted:
                print(f"Requested camera pixel format: {requested_fourcc}")
            else:
                print(
                    f"Warning: camera backend did not accept "
                    f"{requested_fourcc}; using its default format."
                )
        camera.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        camera.set(cv2.CAP_PROP_AUTOFOCUS, 1)
        camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        width = int(camera.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(camera.get(cv2.CAP_PROP_FRAME_HEIGHT))
        print(
            f"Camera resolution: {width}x{height}. Center the barcode, "
            "move closer if it looks small, and hold it steady. Press q to finish."
        )
        frame_number = 0
        added = []
        while True:
            success, frame = camera.read()
            if not success:
                raise RuntimeError("Could not read a frame from the camera.")

            frame_number += 1
            detected = decode_frame(frame) if frame_number % 3 == 0 else []
            if detected:
                detected = detected[:1]
                added = add_barcodes(products, detected)
                if added:
                    save_products(output_path, products)
                    product = added[0]
                else:
                    product = next(
                        item
                        for item in products
                        if item["barcode"] == detected[0]["barcode"]
                        and item["format"] == detected[0]["format"]
                    )

                lookup_errors = []
                if lookup and product.get("lookup_status") not in {
                    "found",
                    "not_found",
                }:
                    lookup_errors = lookup_products([product])
                    for error in lookup_errors:
                        print(f"Product lookup error: {error}")
                save_products(output_path, products)

                print("Barcode captured:")
                print(json.dumps(product, indent=2, ensure_ascii=False))
                result_frame = camera_result_frame(
                    frame,
                    product,
                    lookup_errors[0] if lookup_errors else None,
                )
                cv2.imshow("Product barcode scanner", result_frame)
                cv2.waitKey(3000)
                break

            display = frame.copy()
            frame_height, frame_width = display.shape[:2]
            left = int(frame_width * 0.08)
            right = int(frame_width * 0.92)
            top = int(frame_height * 0.3)
            bottom = int(frame_height * 0.7)
            cv2.rectangle(display, (left, top), (right, bottom), (0, 220, 0), 2)
            cv2.rectangle(display, (0, 0), (display.shape[1], 48), (0, 0, 0), -1)
            cv2.putText(
                display,
                "Scanning barcode - center it and hold still",
                (16, 34),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (255, 255, 255),
                2,
            )
            cv2.imshow("Product barcode scanner", display)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
    finally:
        camera.release()
        cv2.destroyAllWindows()


def main():
    parser = argparse.ArgumentParser(
        description="Scan product barcodes and save their codes to a JSON list."
    )
    input_source = parser.add_mutually_exclusive_group()
    input_source.add_argument("--image", type=Path, help="Image file containing barcode(s)")
    input_source.add_argument(
        "--camera", type=int, metavar="INDEX", help="Webcam index, commonly 0"
    )
    parser.add_argument(
        "--backend",
        choices=("any", "dshow", "msmf"),
        default="any",
        help="Camera capture backend (try dshow for DroidCam on Windows)",
    )
    parser.add_argument(
        "--fourcc",
        choices=("default", "mjpg", "yuy2"),
        default="default",
        help="Camera pixel format (try mjpg or yuy2 for a green preview)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).with_name("products.json"),
        help="Product list JSON file (default: next to this script)",
    )
    parser.add_argument(
        "--lookup",
        action="store_true",
        help="Look up image scans in Open Food Facts (webcam scans look up by default)",
    )
    parser.add_argument(
        "--no-lookup",
        action="store_true",
        help="Skip the Open Food Facts lookup for webcam scans",
    )
    parser.add_argument(
        "--lookup-existing",
        action="store_true",
        help="Look up all products already in the output list",
    )
    args = parser.parse_args()
    if args.image is None and args.camera is None and not args.lookup_existing:
        args.camera = 0

    products = load_products(args.output)
    if (args.image is not None or args.camera is not None) and not args.output.exists():
        save_products(args.output, products)

    if args.lookup_existing:
        for error in lookup_products(products):
            print(f"Warning: {error}")
        save_products(args.output, products)

    if args.image:
        added = add_barcodes(products, scan_image(args.image))
        if added:
            if args.lookup:
                for error in lookup_products(added):
                    print(f"Warning: {error}")
            save_products(args.output, products)
            print("Added to product list:")
            print(json.dumps(added, indent=2, ensure_ascii=False))
        else:
            print("No new barcodes found.")
    elif args.camera is not None:
        require_scanner_libraries()
        backend = {
            "any": cv2.CAP_ANY,
            "dshow": cv2.CAP_DSHOW,
            "msmf": cv2.CAP_MSMF,
        }[args.backend]
        scan_camera(
            args.camera,
            products,
            args.output,
            not args.no_lookup,
            backend,
            args.fourcc,
        )

    print(f"Product list: {args.output.resolve()} ({len(products)} item(s))")


if __name__ == "__main__":
    main()
