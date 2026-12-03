# Weather Conditions Display with Waveshare 2,13inch e-Paper HAT screen for Raspberry Pi Zero 2 W

![](./pic/demo.jpeg)

This Python script fetches weather conditions and air quality from Airly (and wind from an IMGW synoptic station) and displays them on a Waveshare 2.13inch Touch e-Paper HAT screen along with additional images. This has been tested on Raspberry Pi Zero 2 W.

Wind speed (m/s) and direction come from the IMGW public data API (no token needed), by default from the Łódź-Lublinek synoptic station. The arrow points where the wind blows to; without an arrow it is calm. If IMGW is unreachable or its reading is older than 3 hours, the sky icons are shown instead and the rest of the screen is unaffected.

The right-hand panel (white on black) shows the current ISO 8601 week number; in even weeks it is shown as a large "N" with the number and a smiley, in odd weeks with a calendar icon.

## Prerequisites

```
Python 3.x installed on your system
Waveshare 2.13inch Touch e-Paper HAT screen
Environment variable with the API token (AIRLY), e.g. in `.env`
python-dotenv and Pillow Python packages installed (plus gpiozero/spidev on the Pi)
Geographic locations and station IDs defined in a JSON file (default: data.json)
```

## Installation

Clone this repository or download the script.
Install required Python packages using pip3 install -r requirements.txt.
Set AIRLY environment variable (or put `AIRLY=<token>` in `.env`)
Usage

```
python3 weather_display.py [--datafile DATAFILE] [--rotate] [--city CITY] [--location LOCATION] [--preview PNG] [-v]
--datafile: Path to the JSON file containing geographic locations and station IDs. Default is data.json.
--rotate: Rotate the image by 180 degrees (optional).
--city: Specify the city for weather conditions.
--location: Specify the Airly station (a key under `stations` in the data file).
--preview: Save the rendered image to a PNG file instead of using the display (works without the HAT).
-v, --verbose: Enable debug logging.
```

## Example

```
python weather_display.py --rotate --city warsaw --location warsaw_station
```

This command will display weather conditions for Warsaw, Poland, using the station with ID warsaw_station and rotate the output image.

For usage run:

```
python weather_display.py --help
```

## Adding locations

- Add the city coordinates under `geographic_locations` in `data.json`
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
