#!/usr/bin/env python3
"""Fetch current weather / air quality from Airly (plus wind from IMGW) and show it on a Waveshare 2.13" e-Paper HAT (V4).

Flow: read config -> fetch data -> render image in memory -> push it to the display once.
The display is touched only at the very end, so a network failure never leaves it
half-drawn and the panel spends as little time powered as possible.
"""
import argparse
import json
import logging
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from PIL import Image, ImageChops, ImageDraw, ImageFont

BASE_DIR = os.path.dirname(os.path.realpath(__file__))
PIC_DIR = os.path.join(BASE_DIR, "pic")
LIB_DIR = os.path.join(BASE_DIR, "lib")

# Waveshare 2.13" V4 panel in landscape orientation (EPD_HEIGHT x EPD_WIDTH).
CANVAS_W, CANVAS_H = 250, 122
WHITE, BLACK = 255, 0
FONT_FILE = "Font.ttc"
FONT_SIZE = 24

AIRLY_URL = "https://airapi.airly.eu/v2/measurements/point"
IMGW_SYNOP_URL = "https://danepubliczne.imgw.pl/api/data/synop/id/{}"
WIND_MAX_AGE = timedelta(hours=3)  # IMGW publishes hourly; skip wind if the feed got stuck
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
            "Airly station to read measurements from.\n"
            "The location should be available in datafile under stations."
        ),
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
    wind_speed: Optional[float] = None   # m/s
    wind_dir: Optional[float] = None     # degrees, direction the wind blows FROM


def fetch_json(url, headers=None, retries=HTTP_RETRIES):
    """GET a JSON document, retrying on network errors and server-side (5xx) failures."""
    request = Request(url, headers=headers or {})
    for attempt in range(1, retries + 1):
        try:
            with urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
                return json.load(response)
        except HTTPError as e:
            if e.code < 500:  # bad token, wrong location etc. - retrying will not help
                raise
            error = e
        except (URLError, TimeoutError) as e:
            error = e
        log.warning("Request failed (attempt %d/%d): %s", attempt, retries, error)
        if attempt < retries:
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


def fetch_imgw_wind(station_id):
    """Latest wind (speed m/s, direction deg) from an IMGW synoptic station, or (None, None)."""
    try:
        # Single attempt: Airly already succeeded, so the network is up; wind is optional.
        synop = fetch_json(IMGW_SYNOP_URL.format(station_id), retries=1)
        measured = datetime.strptime(
            f"{synop['data_pomiaru']} {synop['godzina_pomiaru']}", "%Y-%m-%d %H"
        ).replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - measured > WIND_MAX_AGE:
            log.warning("IMGW wind reading from %s is too old, skipping it", measured)
            return None, None
        return float(synop["predkosc_wiatru"]), float(synop["kierunek_wiatru"])
    except Exception as e:  # never let the optional wind reading break the display
        log.warning("Could not get wind from IMGW station %s: %s", station_id, e)
        return None, None


def load_weather(args):
    with open(args.datafile) as f:
        config = json.load(f)
    geo = config["geographic_locations"][args.city]
    location_id = config["stations"][args.location]

    token = os.environ.get("AIRLY")
    if not token:
        raise RuntimeError("Missing API token: set AIRLY in .env or environment")

    weather = fetch_airly(geo["latitude"], geo["longitude"], location_id, token)
    wind_station = config.get("wind_stations", {}).get(args.city)
    if wind_station:
        weather.wind_speed, weather.wind_dir = fetch_imgw_wind(wind_station)
    return weather


# ---------------------------------------------------------------------- Drawing
#
# Layout (250 x 122 px), three columns split by thin vertical lines:
#
#   +---------+--------------------+--------+
#   | PM2.5   | wind  sun (or sky) | cal 48 |   week panel, always white on black:
#   | value   | temperature        |  N     |     even ISO weeks: calendar + number,
#   | ------- | ------------------ |        |       big N, smiley
#   | PM10    | humidity           |  :)    |     odd ISO weeks: larger calendar above
#   | value   | pressure           |        |       the number, centred vertically
#   +---------+--------------------+--------+
#
# Values are drawn large with a smaller unit on the same baseline (e.g. "-12.7" + "°C").
# Wind (from IMGW) replaces the decorative sky row, keeping only the sun on the right;
# without wind data the full sky stays.

LINE_W = 2
LINE_INSET = 4          # inner lines stop this far from edges and crossings
LEFT_LINE_X = 79        # between air quality and weather readings
RIGHT_LINE_X = 189      # between weather readings and the week panel
MID_LINE_Y = 59         # splits the two left columns into upper / lower half
CORNER_SIZE = 3
UNIT_FONT_SIZE = 14
WIND_FONT_SIZE = 20

PM_COLUMN_CENTER = LEFT_LINE_X // 2
PM_COLUMN_WIDTH = LEFT_LINE_X - 2 * LINE_INSET
READINGS_X = LEFT_LINE_X + 6                      # common left edge of the reading icons
READINGS_TEXT_X = READINGS_X + 19                 # common left edge of the reading values
WEEK_PANEL_X = RIGHT_LINE_X + 1
WEEK_PANEL_W = CANVAS_W - WEEK_PANEL_X


@lru_cache(maxsize=None)
def load_font(size):
    return ImageFont.truetype(os.path.join(PIC_DIR, FONT_FILE), size)


@lru_cache(maxsize=None)
def load_icon(filename, rotation=0):
    with Image.open(os.path.join(PIC_DIR, filename)) as img:
        img.load()
        return img.rotate(rotation) if rotation else img.copy()


def value_unit_width(value, unit, size=FONT_SIZE, unit_size=UNIT_FONT_SIZE):
    return load_font(size).getlength(value) + 1 + load_font(unit_size).getlength(unit)


class Canvas:
    """1-bit image plus helpers for placing text and icons on it."""

    def __init__(self, width=CANVAS_W, height=CANVAS_H):
        self.width = width
        self.height = height
        self.image = Image.new("1", (width, height), WHITE)
        self._draw = ImageDraw.Draw(self.image)

    def text(self, x, y, text, size=FONT_SIZE, anchor="la"):
        self._draw.text((x, y), text, fill=BLACK, font=load_font(size), anchor=anchor)

    def text_centered(self, center_x, y, text, size=FONT_SIZE):
        """Draw text horizontally centred on center_x, y is the top of the text."""
        self.text(center_x, y, text, size, anchor="mt")

    def text_left_middle(self, x, middle_y, text, size=FONT_SIZE):
        """Draw text starting at x, vertically centred on middle_y (to line up with an icon)."""
        self.text(x, middle_y, text, size, anchor="lm")

    def value_with_unit(self, x, baseline, value, unit, size=FONT_SIZE, unit_size=UNIT_FONT_SIZE):
        """Large value followed by a smaller unit, both sitting on the same baseline."""
        self.text(x, baseline, value, size, anchor="ls")
        self.text(x + load_font(size).getlength(value) + 1, baseline, unit, unit_size, anchor="ls")

    def icon(self, x, y, filename, rotation=0):
        self.image.paste(load_icon(filename, rotation), (x, y))

    def icon_centered(self, center_x, y, filename):
        self.icon(center_x - load_icon(filename).width // 2, y, filename)

    def wind_dial(self, x, y, wind_from_deg):
        """Wind dial with its top-left corner at (x, y); see wind_dial_image()."""
        self.paste(wind_dial_image(wind_sector(wind_from_deg)), x, y)

    def line(self, start, end, width=LINE_W):
        self._draw.line([start, end], fill=BLACK, width=width)

    def paste(self, image, x, y):
        self.image.paste(image, (x, y))


# Only two arrows are drawn by hand; the other six directions are their exact mirror
# images, so all eight look the same. "#" = black pixel. Each sits in the middle of the dial.
ARROW_UP = (
    ".....#.....",
    "....###....",
    "...#####...",
    "..#######..",
    "....###....",
    "....###....",
    "....###....",
    "....###....",
    "....###....",
    "....###....",
    "....###....",
)
ARROW_UP_LEFT = (
    "...........",
    ".######....",
    ".#####.....",
    ".####......",
    ".#####.....",
    ".##.###....",
    ".#...###...",
    "......###..",
    ".......###.",
    "........##.",
    "...........",
)
WIND_DIAL_SIZE = 19         # odd, so the ring and arrows have a single centre pixel
WIND_RING = (7.0, 9.2)      # inner / outer radius of the ring around the arrow

# Sector the arrow points to (0 = up, clockwise in 45° steps) -> (base arrow, mirror operations).
ARROW_SECTORS = {
    0: (ARROW_UP, ()),
    4: (ARROW_UP, (Image.FLIP_TOP_BOTTOM,)),
    6: (ARROW_UP, (Image.TRANSPOSE,)),  # mirrored across the diagonal: left
    2: (ARROW_UP, (Image.TRANSPOSE, Image.FLIP_LEFT_RIGHT)),
    7: (ARROW_UP_LEFT, ()),
    1: (ARROW_UP_LEFT, (Image.FLIP_LEFT_RIGHT,)),
    5: (ARROW_UP_LEFT, (Image.FLIP_TOP_BOTTOM,)),
    3: (ARROW_UP_LEFT, (Image.FLIP_LEFT_RIGHT, Image.FLIP_TOP_BOTTOM)),
}


def wind_sector(wind_from_deg):
    """Arrow sector for a wind direction (the arrow points where the wind blows TO), None = calm."""
    if wind_from_deg is None:
        return None
    return round(((wind_from_deg + 180) % 360) / 45) % 8


@lru_cache(maxsize=None)
def wind_dial_image(sector):
    """Ring with the arrow for the given sector inside; just the ring when sector is None."""
    size, c = WIND_DIAL_SIZE, WIND_DIAL_SIZE // 2
    dial = Image.new("1", (size, size), WHITE)
    for y in range(size):
        for x in range(size):
            if WIND_RING[0] <= math.hypot(x - c, y - c) <= WIND_RING[1]:
                dial.putpixel((x, y), BLACK)
    if sector is not None:
        rows, mirrors = ARROW_SECTORS[sector]
        arrow = Image.new("1", (len(rows[0]), len(rows)), WHITE)
        for y, row in enumerate(rows):
            for x, pixel in enumerate(row):
                if pixel == "#":
                    arrow.putpixel((x, y), BLACK)
        for mirror in mirrors:
            arrow = arrow.transpose(mirror)
        dial.paste(arrow, (c - arrow.width // 2, c - arrow.height // 2))
    return dial


def air_quality_emote(value, norm):
    if value <= norm:
        return "emote_smile.bmp"
    if value <= 2 * norm:
        return "emote_meh.bmp"
    return "emote_bad_air.bmp"


def draw_lines(canvas):
    """Thin dividers; inner ones stop short of edges and crossings so sections read as tiles."""
    h, gap = canvas.height, LINE_INSET
    canvas.line((LEFT_LINE_X, gap), (LEFT_LINE_X, h - 1 - gap))
    canvas.line((RIGHT_LINE_X, 0), (RIGHT_LINE_X, h - 1))
    canvas.line((gap, MID_LINE_Y), (LEFT_LINE_X - gap, MID_LINE_Y))
    canvas.line((LEFT_LINE_X + gap, MID_LINE_Y), (RIGHT_LINE_X - gap, MID_LINE_Y))


def draw_left_corners(canvas):
    # Only on the left: corner.bmp has white pixels, which would notch the black week panel.
    canvas.icon(0, 0, "corner.bmp")
    canvas.icon(0, canvas.height - CORNER_SIZE, "corner.bmp", 90)


def draw_pollutant(canvas, y, icon, value, norm):
    """Pollutant icon + air-quality emote side by side, value/norm centred under them."""
    canvas.icon(6, y, icon)
    baseline = y + 54
    if value is None or norm is None:
        canvas.text(PM_COLUMN_CENTER, baseline, "--", anchor="ms")
        return
    canvas.icon(42, y, air_quality_emote(value, norm))

    text, unit = f"{value:.0f}", f"/{norm:.0f}"
    size = FONT_SIZE
    while size > 12 and value_unit_width(text, unit, size) > PM_COLUMN_WIDTH:
        size -= 1  # very high readings (e.g. "123/15") must not run into the divider
    x = round(PM_COLUMN_CENTER - value_unit_width(text, unit, size) / 2)
    canvas.value_with_unit(x, baseline, text, unit, size)


def draw_air_quality(canvas, weather):
    draw_pollutant(canvas, 2, "pm25_icon.bmp", weather.pm25, weather.pm25_norm)
    draw_pollutant(canvas, MID_LINE_Y + 5, "pm10_icon.bmp", weather.pm10, weather.pm10_norm)


def draw_sky(canvas, x, y):
    canvas.icon(x, y, "sun.bmp")
    canvas.icon(x + 27, y + 2, "clouds_advanced_01.bmp")
    canvas.icon(x + 64, y + 4, "clouds_advanced_02.bmp")


def draw_reading(canvas, icon_y, baseline, value, pattern, unit, icon):
    if value is None:
        draw_sky(canvas, READINGS_X, icon_y)  # decorative filler instead of an empty slot
        return
    canvas.icon(READINGS_X, icon_y, icon)
    canvas.value_with_unit(READINGS_TEXT_X, baseline, pattern.format(value), unit)


def draw_wind(canvas, speed, direction):
    if speed is None:
        draw_sky(canvas, READINGS_X, 6)  # no wind data: keep the decorative sky
        return
    calm = speed < 0.5
    canvas.wind_dial(READINGS_X - 1, 3, None if calm else direction)
    canvas.value_with_unit(READINGS_TEXT_X, 20, f"{speed:.0f}", "m/s", WIND_FONT_SIZE)
    # Decorative sun in the free space on the right (fits even for two-digit speeds).
    canvas.icon(RIGHT_LINE_X - LINE_INSET - load_icon("sun.bmp").width, 4, "sun.bmp")


def draw_conditions(canvas, weather):
    draw_wind(canvas, weather.wind_speed, weather.wind_dir)
    draw_reading(canvas, 26, 51, weather.temp, "{:.1f}", "°C", "termometer.bmp")
    draw_reading(canvas, 66, 88, weather.humi, "{:.0f}", "%", "water_droplet.bmp")
    draw_reading(canvas, 96, 115, weather.pres, "{:.0f}", "hPa", "pressure.bmp")


def week_panel(week):
    """Week panel image, drawn black on white and returned inverted (white on black)."""
    panel = Canvas(WEEK_PANEL_W, CANVAS_H)
    cx = panel.width // 2
    text = str(week)
    if week % 2 == 0:
        calendar, gap, size = "calendar_big_01.bmp", 2, 22
        icon_w = load_icon(calendar).width
        x = round(cx - (icon_w + gap + load_font(size).getlength(text)) / 2)
        panel.icon(x, 3, calendar)
        panel.text_left_middle(x + icon_w + gap, 14, text, size)
        panel.text_centered(cx, 34, "N", 44)
        panel.icon_centered(cx, 84, "emote_smile.bmp")
        return ImageChops.invert(panel.image)

    # Calendar + number as one block, centred on the middle of the screen height.
    calendar, gap = "calendar_big_02.bmp", 6
    icon_h = load_icon(calendar).height
    _, text_top, _, text_bottom = load_font(FONT_SIZE).getbbox(text, anchor="mt")
    y = round((panel.height - (icon_h + gap + text_bottom - text_top)) / 2)
    panel.icon_centered(cx, y, calendar)
    panel.text_centered(cx, y + icon_h + gap - text_top, text)
    return ImageChops.invert(panel.image)


def render(weather, week, rotate=False):
    canvas = Canvas()
    draw_lines(canvas)
    draw_air_quality(canvas, weather)
    draw_conditions(canvas, weather)
    canvas.paste(week_panel(week), WEEK_PANEL_X, 0)
    draw_left_corners(canvas)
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
