#!/usr/bin/env python3
"""Fetch current weather / air quality from Airly (plus wind from IMGW) and show it on a Waveshare 2.13" e-Paper HAT (V4).

Flow: read config -> fetch data -> render image in memory -> push it to the display once.
The display is touched only at the very end, so a network failure never leaves it
half-drawn and the panel spends as little time powered as possible.

Between runs the script keeps the last shown image and the last good readings next to
itself (STATE_FILE, LAST_IMAGE_FILE). That lets it:
  * skip the display entirely when the new image is identical to what is on screen,
  * use the fast, flicker-free partial refresh, with a full refresh now and then to
    clear ghosting,
  * keep showing the last readings, marked with their time, when Airly is unreachable.
"""
import argparse
import json
import logging
import math
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from dataclasses import asdict, dataclass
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
STATE_FILE = os.path.join(BASE_DIR, ".state.json")
LAST_IMAGE_FILE = os.path.join(BASE_DIR, ".last_display.png")

# Waveshare 2.13" V4 panel in landscape orientation (EPD_HEIGHT x EPD_WIDTH).
CANVAS_W, CANVAS_H = 250, 122
WHITE, BLACK = 255, 0
FONT_FILE = "Font.ttc"
FONT_SIZE = 24

# "location" returns the readings of exactly this installation; "point" would interpolate
# nearby sensors for given coordinates (and silently ignore locationId).
AIRLY_URL = "https://airapi.airly.eu/v2/measurements/location"
IMGW_SYNOP_URL = "https://danepubliczne.imgw.pl/api/data/synop/id/{}"
WIND_MAX_AGE = timedelta(hours=3)  # IMGW publishes hourly; skip wind if the feed got stuck
HTTP_TIMEOUT_S = 10
HTTP_RETRIES = 3        # right after boot (cron @reboot) the network may not be up yet
HTTP_RETRY_DELAY_S = 10

# Partial refreshes are fast and do not flash, but leave faint ghosting that builds up;
# a full refresh clears it. Do one after this many partial ones or this much time.
PARTIAL_REFRESHES_BEFORE_FULL = 5
FULL_REFRESH_MAX_AGE = timedelta(hours=12)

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
            "City used for the wind (IMGW station under wind_stations) and\n"
            "the sun position (coordinates under geographic_locations); both optional."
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
        "--full-refresh", action="store_true",
        help="Always do a full display refresh, even if the image did not change.",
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


def fetch_airly(location_id, token):
    query = urlencode({"locationId": location_id})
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
        synop = fetch_json(IMGW_SYNOP_URL.format(station_id))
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


def load_config(path):
    with open(path) as f:
        return json.load(f)


def load_weather(args, config):
    location_id = config["stations"][args.location]

    token = os.environ.get("AIRLY")
    if not token:
        raise RuntimeError("Missing API token: set AIRLY in .env or environment")

    # Both requests mostly wait on the network, so fetch the wind in the background meanwhile.
    wind = {}
    wind_station = config.get("wind_stations", {}).get(args.city)
    wind_thread = None
    if wind_station:
        wind_thread = threading.Thread(
            target=lambda: wind.update(reading=fetch_imgw_wind(wind_station)), daemon=True
        )
        wind_thread.start()

    weather = fetch_airly(location_id, token)
    if wind_thread:
        wind_thread.join()
        weather.wind_speed, weather.wind_dir = wind.get("reading", (None, None))
    return weather


# -------------------------------------------------------------------------- Sun

@dataclass(frozen=True)
class SunSky:
    azimuth: float      # degrees from north, clockwise (90 = east, 180 = south)
    elevation: float    # degrees above the horizon, negative at night
    day_peak: float     # today's highest elevation (at culmination): the top of the sky
    half_arc: float     # degrees from today's sunrise azimuth to south: the sides of the sky


def sun_position(lat, lon, when):
    """(azimuth, elevation) in degrees for an aware datetime; NOAA approximation (< 1°)."""
    when = when.astimezone(timezone.utc)
    hours = when.hour + when.minute / 60 + when.second / 3600
    g = 2 * math.pi / 365 * (when.timetuple().tm_yday - 1 + (hours - 12) / 24)
    eq_time = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                        - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    hour_angle = math.radians((hours * 60 + eq_time + 4 * lon) / 4 - 180)
    lat_r = math.radians(lat)
    cos_zenith = (math.sin(lat_r) * math.sin(decl)
                  + math.cos(lat_r) * math.cos(decl) * math.cos(hour_angle))
    elevation = 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))
    azimuth = math.degrees(math.atan2(
        math.sin(hour_angle),
        math.cos(hour_angle) * math.sin(lat_r) - math.tan(decl) * math.cos(lat_r),
    )) + 180
    return azimuth % 360, elevation


def sun_sky(lat, lon, now):
    """Sun at this moment (now must be timezone-aware), plus today's path to scale the sky."""
    azimuth, elevation = sun_position(lat, lon, now)

    # Today's path, sampled every 10 minutes: how high the sun gets and where it rises.
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = [sun_position(lat, lon, midnight + timedelta(minutes=m)) for m in range(0, 24 * 60, 10)]
    day_peak = max(el for _, el in day)
    sunrise_az = next((az for az, el in day if el >= 0), 90.0)
    return SunSky(
        azimuth=round(azimuth, 1),
        elevation=round(elevation, 1),
        day_peak=round(max(day_peak, 1.0), 1),
        half_arc=round(max(180 - sunrise_az, 1.0), 1),
    )


# ------------------------------------------------------------------------ State

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    # Write-then-rename, so a power cut mid-write never leaves a corrupt file behind.
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def load_last_image():
    try:
        with Image.open(LAST_IMAGE_FILE) as img:
            return img.convert("1")
    except (OSError, ValueError):
        return None


def save_last_image(image):
    tmp = LAST_IMAGE_FILE + ".tmp.png"
    image.save(tmp)
    os.replace(tmp, LAST_IMAGE_FILE)


def needs_full_refresh(state, now):
    if state.get("partial_refreshes", 0) >= PARTIAL_REFRESHES_BEFORE_FULL:
        return True
    try:
        last_full = datetime.fromisoformat(state["last_full_refresh"])
    except (KeyError, ValueError):
        return True
    return now - last_full > FULL_REFRESH_MAX_AGE


def stale_label(updated, now):
    """When the shown readings were taken: time today, otherwise the date."""
    return updated.strftime("%H:%M") if updated.date() == now.date() else f"{updated.day}.{updated.month:02d}"


# ---------------------------------------------------------------------- Drawing
#
# Layout (250 x 122 px), three columns split by thin vertical lines:
#
#   +---------+--------------------+--------+
#   | PM2.5   | wind  sun (or sky) | cal 48 |   week panel, always white on black:
#   | value   | temperature        |  N     |     calendar + ISO week number at the top
#   | ------- | ------------------ |  :)    |       in every week,
#   | PM10    | humidity           |        |     "N" and a smiley below it in even weeks,
#   | value   | pressure           | !14:20 |     an art deco sky with the real sun position
#   |         |                    |        |       there in odd weeks,
#   |         |                    |        |     "!" + time of the readings when they are old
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


def pixel_art(rows):
    """1-bit image from rows of text: "#" = black pixel, anything else = white."""
    image = Image.new("1", (len(rows[0]), len(rows)), WHITE)
    for y, row in enumerate(rows):
        for x, pixel in enumerate(row):
            if pixel == "#":
                image.putpixel((x, y), BLACK)
    return image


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
        arrow = pixel_art(rows)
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
    canvas.icon(READINGS_X, icon_y, icon)
    if value is None:
        canvas.text(READINGS_TEXT_X, baseline, "--", anchor="ls")
        return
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


# 24 px version of emote_smile.bmp (32 px) for the week panel, so the "N" and the smiley
# fit above the stale-data marker. Only the left half is drawn; the right is its mirror.
SMILE_SMALL_LEFT_HALF = (
    ".........###",
    "......######",
    ".....###....",
    "....##......",
    "...##.......",
    "..##........",
    ".##.........",
    ".##.........",
    "##...####...",
    "##..#....#..",
    "##..........",
    "##..........",
    "##..........",
    "##..........",
    "##..........",
    ".##.........",
    ".##..#......",
    ".##...##....",
    "..##...#####",
    "...##.....##",
    "....##......",
    ".....###....",
    "......######",
    ".........###",
)

# Week panel layout (y positions inside the 60 x 122 panel), the same in every week:
#   calendar + week number at the top, in even weeks "N" and a smiley below it,
#   and the "!HH:MM" stale-data marker in the bottom strip when the readings are old.
WEEK_TOP_Y = 3
WEEK_NUMBER_SIZE = 22
WEEK_N_Y = 33
DECO_N_SIZE = 24        # art deco "N": square, heavy strokes with a thin inline
DECO_N_STROKE = 5
WEEK_SMILE_Y = 70
STALE_FONT_SIZE = 16
STALE_BASELINE = CANVAS_H - 7
SUNBURST_TOP, SUNBURST_BOTTOM = 31, 97   # art deco sunburst filling odd weeks
SUNBURST_RAYS = 12                       # rays split the half circle into this many parts
SUN_DISC_R, SUN_RING_R, SUN_RAYS_FROM = 5, 8, 11
SUN_RAY_STEP = 15       # degrees between the rays of the positioned sun
FAINT_DOT_EVERY = 3     # at night only every 3rd pixel of the sun and its rays is drawn


@lru_cache(maxsize=None)
def deco_n_image():
    """Art deco "N": heavy strokes with one thin line running inside all of them.

    Built row by row, so every stroke is exactly DECO_N_STROKE wide with the inline in
    its middle ("##.##"), and the letter is the same when turned upside down.
    """
    size, stroke = DECO_N_SIZE, DECO_N_STROKE
    end, inline = size - 1, stroke // 2
    rows = []
    for y in range(size):
        row = ["."] * size
        diagonal = round(y * (size - stroke) / end)   # left edge of the diagonal stroke
        for x0 in (0, diagonal, size - stroke):        # left stem, diagonal, right stem
            row[x0:x0 + stroke] = "#" * stroke
        if 0 < y < end:                                # inline stops 1 px short of the ends
            for x0 in (0, diagonal, size - stroke):
                row[x0 + inline] = "."
        rows.append("".join(row))
    return pixel_art(rows)


@lru_cache(maxsize=None)
def small_smile_image():
    return pixel_art([row + row[::-1] for row in SMILE_SMALL_LEFT_HALF])


@lru_cache(maxsize=None)
def sunburst_image(width):
    """Art deco sunburst in a thin frame: half sun at the bottom, rays out to the frame.

    Drawn once and then made exactly symmetric by mirroring the left half onto the right.
    """
    height = SUNBURST_BOTTOM - SUNBURST_TOP + 1
    image = Image.new("1", (width, height), WHITE)
    draw = ImageDraw.Draw(image)
    left, right, bottom = LINE_INSET, width - 1 - LINE_INSET, height - 1
    cx = (width - 1) / 2
    sun_r, ring_r, rays_from = 5, 8, 11

    draw.rectangle((left, 0, right, bottom), outline=BLACK)
    draw.pieslice((cx - sun_r, bottom - sun_r, cx + sun_r, bottom + sun_r), 180, 360, fill=BLACK)
    draw.arc((cx - ring_r, bottom - ring_r, cx + ring_r, bottom + ring_r), 180, 360, fill=BLACK)
    for i in range(1, SUNBURST_RAYS):
        angle = math.pi * i / SUNBURST_RAYS
        dx, dy = -math.cos(angle), -math.sin(angle)
        # Ray ends where it meets the frame: the side for flat rays, the top for steep ones.
        to_side = (cx - left) / abs(dx) if abs(dx) > 1e-9 else math.inf
        length = min(to_side, bottom / -dy)
        draw.line((cx + dx * rays_from, bottom + dy * rays_from,
                   cx + dx * length, bottom + dy * length), fill=BLACK)

    half = image.crop((0, 0, width // 2, height))
    image.paste(half.transpose(Image.FLIP_LEFT_RIGHT), (width - width // 2, 0))
    return image


def _dotted_line(draw, x0, y0, x1, y1):
    length = math.hypot(x1 - x0, y1 - y0)
    for step in range(0, int(length) + 1, FAINT_DOT_EVERY):
        t = step / length if length else 0
        draw.point((round(x0 + (x1 - x0) * t), round(y0 + (y1 - y0) * t)), fill=BLACK)


def _dotted_circle(draw, cx, cy, r):
    count = max(8, round(2 * math.pi * r / FAINT_DOT_EVERY))
    for i in range(count):
        a = 2 * math.pi * i / count
        draw.point((round(cx + r * math.cos(a)), round(cy + r * math.sin(a))), fill=BLACK)


@lru_cache(maxsize=None)
def sky_image(width, sun):
    """Art deco sky with the sun where it really is, seen facing south.

    The frame is today's sky: the sun rises at the left edge, touches the top when it
    culminates and sets at the right edge; the bottom line is the horizon.
    Rays go from the sun to the frame in every direction. At night the sun sits on
    the horizon and is only dotted in.
    """
    height = SUNBURST_BOTTOM - SUNBURST_TOP + 1
    image = Image.new("1", (width, height), WHITE)
    left, right, bottom = LINE_INSET, width - 1 - LINE_INSET, height - 1
    sky = Image.new("1", (right - left + 1, height), WHITE)   # frame-sized, clips the rays
    draw = ImageDraw.Draw(sky)
    margin = SUN_RING_R + 1
    mid = (sky.width - 1) / 2

    # At night the azimuth is outside today's arc, so the sun waits on the horizon at the
    # west edge until midnight and at the east edge after it.
    side = max(-1.0, min(1.0, (sun.azimuth - 180) / sun.half_arc))
    x = mid + side * (mid - margin)
    night = sun.elevation < 0
    if night:
        y = bottom
    else:
        y = max(margin, bottom - sun.elevation / sun.day_peak * (bottom - margin))
    x, y = round(x), round(y)

    far = sky.width + sky.height
    for angle in range(0, 360, SUN_RAY_STEP):
        dx, dy = math.sin(math.radians(angle)), -math.cos(math.radians(angle))
        start = (x + dx * SUN_RAYS_FROM, y + dy * SUN_RAYS_FROM)
        end = (x + dx * far, y + dy * far)
        if night:
            _dotted_line(draw, *start, *end)
        else:
            draw.line((start, end), fill=BLACK)
    if night:
        _dotted_circle(draw, x, y, SUN_RING_R)
        _dotted_circle(draw, x, y, SUN_DISC_R - 2)
    else:
        draw.ellipse((x - SUN_DISC_R, y - SUN_DISC_R, x + SUN_DISC_R, y + SUN_DISC_R), fill=BLACK)
        draw.ellipse((x - SUN_RING_R, y - SUN_RING_R, x + SUN_RING_R, y + SUN_RING_R), outline=BLACK)
    draw.rectangle((0, 0, sky.width - 1, bottom), outline=BLACK)

    image.paste(sky, (left, 0))
    return image


def draw_stale_marker(panel, label):
    """'!' plus the time of the last good readings, at the bottom of the panel."""
    font, mark, gap = load_font(STALE_FONT_SIZE), "!", 2
    x = round(panel.width / 2 - (font.getlength(mark) + gap + font.getlength(label)) / 2)
    panel.text(x, STALE_BASELINE, mark, STALE_FONT_SIZE, anchor="ls")
    panel.text(x + font.getlength(mark) + gap, STALE_BASELINE, label, STALE_FONT_SIZE, anchor="ls")


def week_panel(week, stale_label=None, sun=None):
    """Week panel image, drawn black on white and returned inverted (white on black).

    stale_label: when set, the readings are old (Airly unreachable) and the panel shows
    "!" with that label at the bottom.
    sun: SunSky for odd weeks; without it a static, decorative sunburst is drawn.
    """
    panel = Canvas(WEEK_PANEL_W, CANVAS_H)
    cx = panel.width // 2

    calendar, gap, text = "calendar_big_01.bmp", 2, str(week)
    icon = load_icon(calendar)
    x = round(cx - (icon.width + gap + load_font(WEEK_NUMBER_SIZE).getlength(text)) / 2)
    panel.icon(x, WEEK_TOP_Y, calendar)
    panel.text_left_middle(x + icon.width + gap, WEEK_TOP_Y + icon.height // 2, text, WEEK_NUMBER_SIZE)

    if week % 2 == 0:
        letter = deco_n_image()
        panel.paste(letter, cx - letter.width // 2, WEEK_N_Y)
        smile = small_smile_image()
        panel.paste(smile, cx - smile.width // 2, WEEK_SMILE_Y)
    else:
        sky = sky_image(panel.width, sun) if sun else sunburst_image(panel.width)
        panel.paste(sky, 0, SUNBURST_TOP)
    if stale_label:
        draw_stale_marker(panel, stale_label)
    return ImageChops.invert(panel.image)


def render(weather, week, rotate=False, stale_label=None, sun=None):
    canvas = Canvas()
    draw_lines(canvas)
    draw_air_quality(canvas, weather)
    draw_conditions(canvas, weather)
    canvas.paste(week_panel(week, stale_label, sun), WEEK_PANEL_X, 0)
    draw_left_corners(canvas)
    return canvas.image.rotate(180) if rotate else canvas.image


# ---------------------------------------------------------------------- Display

def show_on_epaper(image, on_screen=None):
    """Full refresh when on_screen is None, otherwise a partial one from on_screen to image."""
    # Imported lazily: the driver probes the board and sets up GPIO/SPI on import,
    # which is slow on a Pi Zero and impossible off-device (e.g. with --preview).
    if LIB_DIR not in sys.path:
        sys.path.append(LIB_DIR)
    from waveshare_epd import epd2in13_V4

    epd = epd2in13_V4.EPD()
    if epd.init() != 0:
        raise RuntimeError("e-Paper initialisation failed")
    try:
        if on_screen is None:
            # Full refresh: flashes, but removes ghosting, so no epd.Clear() beforehand.
            epd.displayPartBaseImage(epd.getbuffer(image))
        else:
            # The panel lost power since the last run, so the controller no longer knows
            # what it shows. Load that into the "previous image" RAM (0x26) first; the
            # partial update then switches only the pixels that differ.
            epd.send_command(0x26)
            epd.send_data2(epd.getbuffer(on_screen))
            epd.displayPartial(epd.getbuffer(image))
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
        config = load_config(args.datafile)
        state = load_state()
        now = datetime.now()
        label = None
        try:
            weather = load_weather(args, config)
            state["weather"], state["updated"] = asdict(weather), now.isoformat()
        except Exception:
            if "weather" not in state:
                raise
            log.exception("Could not fetch new readings, showing the last ones")
            weather = Weather(**state["weather"])
            label = stale_label(datetime.fromisoformat(state["updated"]), now)
        log.info("Weather: %s", weather)

        sun = None
        coords = config.get("geographic_locations", {}).get(args.city)
        if coords:
            sun = sun_sky(float(coords["latitude"]), float(coords["longitude"]),
                          now.astimezone())
            log.info("Sun: %s", sun)

        week = date.today().isocalendar()[1]  # ISO 8601 week number
        image = render(weather, week, rotate=args.rotate, stale_label=label, sun=sun)
        if args.preview:
            image.save(args.preview)
            log.info("Preview saved to %s", args.preview)
            return 0

        on_screen = load_last_image()
        if on_screen is not None and not args.full_refresh and on_screen.tobytes() == image.tobytes():
            log.info("Image unchanged, leaving the display asleep")
        elif on_screen is None or args.full_refresh or needs_full_refresh(state, now):
            log.info("Full refresh")
            show_on_epaper(image)
            save_last_image(image)
            state["partial_refreshes"], state["last_full_refresh"] = 0, now.isoformat()
        else:
            log.info("Partial refresh")
            show_on_epaper(image, on_screen)
            save_last_image(image)
            state["partial_refreshes"] = state.get("partial_refreshes", 0) + 1
        save_state(state)
    except Exception:
        log.exception("Failed to update the weather display")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
