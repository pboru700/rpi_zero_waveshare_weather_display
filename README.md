# Weather Conditions Display with Waveshare 2,13inch e-Paper HAT screen for Raspberry Pi Zero 2 W

![](./pic/demo.jpeg)

This Python script fetches weather conditions from specified sources and displays them on a Waveshare 2.13inch Touch e-Paper HAT screen along with additional images. It supports fetching data from Airly, and AQICN APIs. This have been tested on Raspberry Pi Zero 2 W.

The right-hand panel shows the current ISO 8601 week number; in even weeks it is shown as a large "N" with the number and a smiley, in odd weeks with a calendar icon.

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
python3 weather_display.py [--datafile DATAFILE] [--rotate] [--city CITY] [--location LOCATION] [--source SOURCE] [--preview PNG] [-v]
--datafile: Path to the JSON file containing geographic locations and station IDs. Default is data.json.
--rotate: Rotate the image by 180 degrees (optional).
--city: Specify the city for weather conditions.
--location: Specify the location ID for the chosen station.
--source: Chose source for weather data, available choices are: airly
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

## Adding sources

- Add required API token to e.g. `.env` (variable name = source name in upper case)
- Write a `fetch_<source>(lat, lon, location_id, token)` function returning a `Weather` object
- Register it in the `PROVIDERS` dictionary (it becomes a valid `--source` choice automatically)
- Add `geographic_locations` and `stations` to `data.json` file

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
