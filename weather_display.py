#!/usr/bin/env python3
"""Fetch current weather / air quality and show it on a Waveshare 2.13" e-Paper HAT (V4).

Flow: read config -> fetch data -> render image in memory -> push it to the display once.
The display is touched only at the very end, so a network failure never leaves it
half-drawn and the panel spends as little time powered as possible.
"""
import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = os.path.dirname(os.path.realpath(__file__))
PIC_DIR = os.path.join(BASE_DIR, "pic")
LIB_DIR = os.path.join(BASE_DIR, "lib")

# Waveshare 2.13" V4 panel in landscape orientation (EPD_HEIGHT x EPD_WIDTH).
CANVAS_W, CANVAS_H = 250, 122
WHITE, BLACK = 255, 0
FONT_FILE = "Font.ttc"
FONT_SIZE = 24

AIRLY_URL = "https://airapi.airly.eu/v2/measurements/point"
HTTP_TIMEOUT_S = 10
HTTP_RETRIES = 3        # right after boot (cron @reboot) the network may not be up yet
HTTP_RETRY_DELAY_S = 10

log = logging.getLogger("weather_display")


# --------------------------------------------------------------------------- CLI

def parse_args():
    parser = argparse.ArgumentParser(
        description="Get weather conditions and show them on the e-Paper display.",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--datafile", default=os.path.join(BASE_DIR, "data.json"),
        help="Path to file with JSON formatted data.",
    )
    parser.add_argument(
        "--rotate", action="store_true",
        help="Rotates image by 180 degrees when provided.",
    )
    parser.add_argument(
        "--city", default="lodz",
        help=(
            "City to check weather conditions.\n"
            "The city should be available in datafile under geographic_locations."
        ),
    )
    parser.add_argument(
        "--location", default="lodz_bartoka",
        help=(
            "Location ID for the chosen station.\n"
            "The location should be available in datafile under stations/<api_provider>."
        ),
    )
    parser.add_argument(
        "--source", default="airly", choices=sorted(PROVIDERS),
        help="Choose source for weather data.",
    )
    parser.add_argument(
        "--preview", metavar="PNG",
        help="Save the rendered image to a file instead of using the display\n"
             "(works without the e-Paper HAT, e.g. on a laptop).",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args()


# ------------------------------------------------------------------------- Data

@dataclass
class Weather:
    temp: Optional[float] = None
    humi: Optional[float] = None
    pres: Optional[float] = None
    pm25: Optional[float] = None
    pm10: Optional[float] = None
    pm25_norm: Optional[float] = None
    pm10_norm: Optional[float] = None


def fetch_json(url, headers=None):
    """GET a JSON document, retrying on network errors and server-side (5xx) failures."""
    request = Request(url, headers=headers or {})
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            with urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
                return json.load(response)
        except HTTPError as e:
            if e.code < 500:  # bad token, wrong location etc. - retrying will not help
                raise
            error = e
        except (URLError, TimeoutError) as e:
            error = e
        log.warning("Request failed (attempt %d/%d): %s", attempt, HTTP_RETRIES, error)
        if attempt < HTTP_RETRIES:
            time.sleep(HTTP_RETRY_DELAY_S)
    raise ConnectionError(f"Could not fetch {url}: {error}")


def fetch_airly(lat, lon, location_id, token):
    query = urlencode({"lat": lat, "lng": lon, "locationId": location_id})
    payload = fetch_json(
        f"{AIRLY_URL}?{query}",
        headers={"Accept": "application/json", "apikey": token},
    )
    current = payload["current"]
    values = {v["name"]: v["value"] for v in current["values"]}
    norms = {s["pollutant"]: s["limit"] for s in current["standards"]}
    return Weather(
        temp=values.get("TEMPERATURE"),
        humi=values.get("HUMIDITY"),
        pres=values.get("PRESSURE"),
        pm25=values.get("PM25"),
        pm10=values.get("PM10"),
        pm25_norm=norms.get("PM25"),
        pm10_norm=norms.get("PM10"),
    )


# To add a source: write fetch_<name>(lat, lon, location_id, token) -> Weather and register it here.
PROVIDERS = {"airly": fetch_airly}


def load_weather(args):
    with open(args.datafile) as f:
        config = json.load(f)
    geo = config["geographic_locations"][args.city]
    location_id = config["stations"][args.source][args.location]

    token = os.environ.get(args.source.upper())
    if not token:
        raise RuntimeError(f"Missing API token: set {args.source.upper()} in .env or environment")

    return PROVIDERS[args.source](geo["latitude"], geo["longitude"], location_id, token)


# ---------------------------------------------------------------------- Drawing

@lru_cache(maxsize=None)
def load_font(size):
    return ImageFont.truetype(os.path.join(PIC_DIR, FONT_FILE), size)


@lru_cache(maxsize=None)
def load_icon(filename, rotation=0):
    with Image.open(os.path.join(PIC_DIR, filename)) as img:
        img.load()
        return img.rotate(rotation) if rotation else img.copy()


class Canvas:
    """1-bit image plus helpers for placing text and icons on it."""

    def __init__(self, width=CANVAS_W, height=CANVAS_H):
        self.width = width
        self.height = height
        self.image = Image.new("1", (width, height), WHITE)
        self._draw = ImageDraw.Draw(self.image)

    def text(self, x, y, text, size=FONT_SIZE):
        self._draw.text((x, y), text, fill=BLACK, font=load_font(size))

    def icon(self, x, y, filename, rotation=0):
        self.image.paste(load_icon(filename, rotation), (x, y))

    def line(self, start, end, width):
        self._draw.line([start, end], fill=BLACK, width=width)


def air_quality_emote(value, norm):
    if value <= norm:
        return "emote_smile.bmp"
    if value <= 2 * norm:
        return "emote_meh.bmp"
    return "emote_bad_air.bmp"


def draw_frame(canvas, line_width=4, corner_size=3):
    """Cross splitting the screen into quadrants plus rounded corners."""
    w, h = canvas.width, canvas.height
    x_mid = w // 2 - line_width // 2
    y_mid = h // 2 - line_width // 2
    canvas.line((1, y_mid), (w, y_mid), line_width)
    canvas.line((x_mid, 1), (x_mid, h), line_width)

    far_x, far_y = w - corner_size, h - corner_size
    canvas.icon(0, 0, "corner.bmp")
    canvas.icon(far_x, 0, "corner.bmp", 270)
    canvas.icon(0, far_y, "corner.bmp", 90)
    canvas.icon(far_x, far_y, "corner.bmp", 180)


def draw_pollutant(canvas, x, icon_y, text_y, icon, value, norm):
    canvas.icon(x + 22, icon_y, icon)
    if value is None or norm is None:
        canvas.text(x + 4, text_y, "--")
        return
    canvas.icon(x + 62, icon_y, air_quality_emote(value, norm))
    canvas.text(x + 4, text_y, f"{value}/{norm}")


def draw_air_quality(canvas, weather, x=6, y=4):
    """Left half: PM2.5 (upper quadrant) and PM10 (lower quadrant)."""
    draw_pollutant(canvas, x, y, y + 29, "pm25_icon.bmp", weather.pm25, weather.pm25_norm)
    draw_pollutant(canvas, x, y + 62, y + 92, "pm10_icon.bmp", weather.pm10, weather.pm10_norm)


def draw_sky(canvas, x, y):
    canvas.icon(x, y, "sun.bmp")
    canvas.icon(x + 36, y + 2, "clouds_advanced_01.bmp")
    canvas.icon(x + 76, y + 4, "clouds_advanced_02.bmp")


def draw_reading(canvas, x, y, value, unit, icon, font_size=FONT_SIZE):
    if value is None:
        draw_sky(canvas, x, y)  # decorative filler instead of an empty slot
        return
    canvas.text(x + 20, y, f"{value}{unit}", font_size)
    canvas.icon(x + 2, y + 2, icon)


def draw_conditions(canvas, weather):
    """Right half: temperature, humidity and pressure under a decorative sky."""
    draw_sky(canvas, 134, 6)
    draw_reading(canvas, 132, 24, weather.temp, "°C", "termometer.bmp")
    draw_reading(canvas, 130, 64, weather.humi, "%", "water_droplet.bmp")
    draw_reading(canvas, 126, 94, weather.pres, "hPa", "pressure.bmp", font_size=20)


def render(weather, rotate=False):
    canvas = Canvas()
    draw_frame(canvas)
    draw_air_quality(canvas, weather)
    draw_conditions(canvas, weather)
    return canvas.image.rotate(180) if rotate else canvas.image


# ---------------------------------------------------------------------- Display

def show_on_epaper(image):
    # Imported lazily: the driver probes the board and sets up GPIO/SPI on import,
    # which is slow on a Pi Zero and impossible off-device (e.g. with --preview).
    if LIB_DIR not in sys.path:
        sys.path.append(LIB_DIR)
    from waveshare_epd import epd2in13_V4

    epd = epd2in13_V4.EPD()
    if epd.init() != 0:
        raise RuntimeError("e-Paper initialisation failed")
    try:
        # A single full refresh; it also removes ghosting, so no epd.Clear() beforehand.
        epd.displayPartBaseImage(epd.getbuffer(image))
    finally:
        log.info("Putting the display to sleep")
        epd.sleep()


# ------------------------------------------------------------------------- Main

def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv(os.path.join(BASE_DIR, ".env"))

    try:
        weather = load_weather(args)
        log.info("Weather: %s", weather)
        image = render(weather, rotate=args.rotate)
        if args.preview:
            image.save(args.preview)
            log.info("Preview saved to %s", args.preview)
        else:
            show_on_epaper(image)
    except Exception:
        log.exception("Failed to update the weather display")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
