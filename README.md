# Weather Conditions Display with Waveshare 2,13inch e-Paper HAT screen for Raspberry Pi Zero 2 W

![](./pic/demo.jpeg)

This Python script fetches weather conditions and air quality from Airly (and wind from an IMGW synoptic station) and displays them on a Waveshare 2.13inch Touch e-Paper HAT screen along with additional images. This has been tested on Raspberry Pi Zero 2 W.

Wind speed (m/s) and direction come from the IMGW public data API (no token needed), by default from the Łódź-Lublinek synoptic station. The arrow points where the wind blows to; without an arrow it is calm. If IMGW is unreachable or its reading is older than 3 hours, the sky icons are shown instead and the rest of the screen is unaffected.

Air quality, temperature, humidity and pressure are read from one Airly installation (by its ID), not interpolated from nearby sensors.

The right-hand panel (white on black) shows a calendar icon with the current ISO 8601 week number at the top, the same in every week; in even weeks an art deco "N" and a smiley appear below it.

In odd weeks the rest of the panel is an art deco sky showing where the sun really is at the coordinates of `--city` (under `geographic_locations`), recalculated at every refresh. The frame is today's sky seen facing south: the sun rises at the left edge, climbs until it culminates at the top and sets at the right edge; the bottom line is the horizon. Rays go from the sun to the frame. At night the sun sits on the horizon and is only dotted in. Without coordinates a static sunburst is shown.

### Refreshing and old data

The script remembers what it last put on the screen (`.last_display.png`) and the last good readings (`.state.json`), both next to the script:

- if the new image is identical to the one on screen, the display is not touched at all,
- otherwise it uses the fast partial refresh (no flashing); every 6th refresh, or when the last full one is more than 12 hours old, is a full refresh to clear ghosting (`--full-refresh` forces one),
- if Airly cannot be reached, the last readings stay on screen and the week panel shows `!` with the time they were taken (or the date, if not from today).

Delete both files to start from scratch (the next refresh will be a full one).

## Prerequisites

```
Python 3.x installed on your system
Waveshare 2.13inch Touch e-Paper HAT screen
Environment variable with the API token (AIRLY), e.g. in `.env`
python-dotenv and Pillow Python packages installed (plus gpiozero/spidev on the Pi)
Station IDs (and optionally coordinates) defined in a JSON file (default: data.json)
```

## Installation

Clone this repository or download the script.
Install required Python packages using pip3 install -r requirements.txt.
Set AIRLY environment variable (or put `AIRLY=<token>` in `.env`)
Usage

```
python3 weather_display.py [--datafile DATAFILE] [--rotate] [--city CITY] [--location LOCATION] [--preview PNG] [--full-refresh] [-v]
--datafile: Path to the JSON file containing station IDs and coordinates. Default is data.json.
--rotate: Rotate the image by 180 degrees (optional).
--city: Specify the city whose IMGW station gives the wind (a key under `wind_stations`) and whose coordinates give the sun position (a key under `geographic_locations`).
--location: Specify the Airly station (a key under `stations` in the data file).
--preview: Save the rendered image to a PNG file instead of using the display (works without the HAT).
--full-refresh: Always do a full refresh of the display, even when nothing changed.
-v, --verbose: Enable debug logging.
```

## Example

```
python weather_display.py --rotate --city warsaw --location warsaw_station
```

This command will display weather conditions from the Airly station saved as warsaw_station, with wind from the IMGW station saved for warsaw, and rotate the output image.

For usage run:

```
python weather_display.py --help
```

## Adding locations

- Optionally add the city coordinates under `geographic_locations` (for the sun position)
- Add the Airly installation ID under `stations` in `data.json` (name -> ID)
- Optionally add the IMGW synoptic station ID under `wind_stations` (city -> ID, e.g. `"lodz": "12465"`); station list: https://danepubliczne.imgw.pl/api/data/synop

## Adding script execution to cron

For simplification cron schedule `bash_trigger.sh` script can be used.
In order to start python script during reboot add:

```
@reboot <bash_trigger_script_path>/bash_trigger.sh <path_to_weather_script>
```

## Notes

Make sure to set up the required environment variables for API tokens.
Ensure the specified city and location ID are available in the provided data file.
Airly API documentation can be found here: https://developer.airly.org/en/docs. Register to grab API TOKEN.
Module `waveshare_epd` origin can be found here: https://github.com/waveshare/Touch_e-Paper_HAT.
Display manual can be found here: https://www.waveshare.com/wiki/2.13inch_Touch_e-Paper_HAT_Manual#Download_the_Demo
