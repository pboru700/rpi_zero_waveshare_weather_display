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
from datetime import date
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
#
# Layout (250 x 122 px), three columns split by vertical lines:
#
#   +---------+--------------------+--------+
#   | PM2.5   | sky                | cal 48 |   even ISO weeks: calendar + number, N, smiley;
#   | value   | temperature        |  N     |   odd weeks: larger calendar icon
#   +---------+--------------------+        |   above the week number only
#   | PM10    | humidity           |  :)    |
#   | value   | pressure           |        |
#   +---------+--------------------+--------+

LINE_W = 4
LEFT_LINE_X = 79        # between air quality and weather readings
RIGHT_LINE_X = 189      # between weather readings and the week panel
MID_LINE_Y = 59         # splits the two left columns into upper / lower half
CORNER_SIZE = 3

PM_COLUMN_CENTER = LEFT_LINE_X // 2
PM_COLUMN_WIDTH = LEFT_LINE_X - LINE_W
WEEK_COLUMN_CENTER = (RIGHT_LINE_X + LINE_W // 2 + CANVAS_W) // 2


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

    def text_centered(self, center_x, y, text, size=FONT_SIZE, max_width=None):
        """Draw text horizontally centred on center_x; shrink the font if it is wider than max_width."""
        while max_width and size > 10 and load_font(size).getlength(text) > max_width:
            size -= 1
        self._draw.text((center_x, y), text, fill=BLACK, font=load_font(size), anchor="mt")

    def text_left_middle(self, x, middle_y, text, size=FONT_SIZE):
        """Draw text starting at x, vertically centred on middle_y (to line up with an icon)."""
        self._draw.text((x, middle_y), text, fill=BLACK, font=load_font(size), anchor="lm")

    def icon(self, x, y, filename, rotation=0):
        self.image.paste(load_icon(filename, rotation), (x, y))

    def icon_centered(self, center_x, y, filename):
        self.icon(center_x - load_icon(filename).width // 2, y, filename)

    def line(self, start, end, width=LINE_W):
        self._draw.line([start, end], fill=BLACK, width=width)


def air_quality_emote(value, norm):
    if value <= norm:
        return "emote_smile.bmp"
    if value <= 2 * norm:
        return "emote_meh.bmp"
    return "emote_bad_air.bmp"


def draw_frame(canvas):
    w, h = canvas.width, canvas.height
    canvas.line((LEFT_LINE_X, 1), (LEFT_LINE_X, h))
    canvas.line((RIGHT_LINE_X, 1), (RIGHT_LINE_X, h))
    canvas.line((1, MID_LINE_Y), (RIGHT_LINE_X, MID_LINE_Y))

    far_x, far_y = w - CORNER_SIZE, h - CORNER_SIZE
    canvas.icon(0, 0, "corner.bmp")
    canvas.icon(far_x, 0, "corner.bmp", 270)
    canvas.icon(0, far_y, "corner.bmp", 90)
    canvas.icon(far_x, far_y, "corner.bmp", 180)


def draw_pollutant(canvas, y, icon, value, norm):
    """Pollutant icon + air-quality emote side by side, value/norm centred under them."""
    canvas.icon(6, y, icon)
    if value is None or norm is None:
        canvas.text_centered(PM_COLUMN_CENTER, y + 34, "--")
        return
    canvas.icon(42, y, air_quality_emote(value, norm))
    canvas.text_centered(PM_COLUMN_CENTER, y + 34, f"{value:.0f}/{norm:.0f}", max_width=PM_COLUMN_WIDTH)


def draw_air_quality(canvas, weather):
    draw_pollutant(canvas, 2, "pm25_icon.bmp", weather.pm25, weather.pm25_norm)
    draw_pollutant(canvas, MID_LINE_Y + 5, "pm10_icon.bmp", weather.pm10, weather.pm10_norm)


def draw_sky(canvas, x, y):
    canvas.icon(x, y, "sun.bmp")
    canvas.icon(x + 27, y + 2, "clouds_advanced_01.bmp")
    canvas.icon(x + 64, y + 4, "clouds_advanced_02.bmp")


def draw_reading(canvas, x, y, text, icon, font_size=FONT_SIZE):
    if text is None:
        draw_sky(canvas, x, y)  # decorative filler instead of an empty slot
        return
    canvas.text(x + 18, y, text, font_size)
    canvas.icon(x, y + 2, icon)


def fmt(value, pattern):
    return None if value is None else pattern.format(value)


def draw_conditions(canvas, weather):
    x = LEFT_LINE_X + 5
    draw_sky(canvas, x, 6)
    draw_reading(canvas, x, 24, fmt(weather.temp, "{:.1f}°C"), "termometer.bmp")
    draw_reading(canvas, x, 64, fmt(weather.humi, "{:.0f}%"), "water_droplet.bmp")
    draw_reading(canvas, x, 94, fmt(weather.pres, "{:.0f}hPa"), "pressure.bmp", font_size=20)


def draw_week(canvas, week):
    """ISO week number; even weeks: calendar + number on top, then a big "N" and a smiley."""
    cx = WEEK_COLUMN_CENTER
    if week % 2 == 0:
        calendar, gap, size = "calendar_big_01.bmp", 2, 22
        icon_w = load_icon(calendar).width
        x = round(cx - (icon_w + gap + load_font(size).getlength(str(week))) / 2)
        canvas.icon(x, 3, calendar)
        canvas.text_left_middle(x + icon_w + gap, 14, str(week), size)
        canvas.text_centered(cx, 34, "N", 44)
        canvas.icon_centered(cx, 84, "emote_smile.bmp")
    else:
        # Calendar + number as one block, centred on the middle of the screen height.
        calendar, gap, text = "calendar_big_02.bmp", 6, str(week)
        _, text_top, _, text_bottom = load_font(FONT_SIZE).getbbox(text, anchor="mt")
        block_h = load_icon(calendar).height + gap + (text_bottom - text_top)
        y = round((canvas.height - block_h) / 2)
        canvas.icon_centered(cx, y, calendar)
        canvas.text_centered(cx, y + load_icon(calendar).height + gap - text_top, text)


def render(weather, week, rotate=False):
    canvas = Canvas()
    draw_frame(canvas)
    draw_air_quality(canvas, weather)
    draw_conditions(canvas, weather)
    draw_week(canvas, week)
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
        week = date.today().isocalendar()[1]  # ISO 8601 week number
        image = render(weather, week, rotate=args.rotate)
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
