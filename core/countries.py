"""The one country list every form on the site offers.

``countries.txt`` lists a "Top Countries" section first, then every country under
its region. Registration, onboarding ("About you") and surveys all present
``ordered_countries()`` -- top countries first, the rest alphabetically -- and
validate a typed value with ``region_for_country``. Nothing else keeps a copy.
"""

from pathlib import Path

COUNTRIES_CONFIG_PATH = Path(__file__).with_name("countries.txt")
TOP_COUNTRIES_SECTION = "Top Countries"


def _country_config_section(line):
    if not line.startswith("["):
        return None
    if not line.endswith("]"):
        return None

    section = line[1:-1].strip()
    return section


def _add_country_to_config(countries_by_region, top_countries, section, country):
    if section is None:
        return

    if section == TOP_COUNTRIES_SECTION:
        top_countries.append(country)
        return

    region_countries = countries_by_region.setdefault(section, [])
    region_countries.append(country)


def _build_countries_config() -> tuple[dict[str, list[str]], list[str]]:
    top_countries: list[str] = []
    countries_by_region: dict[str, list[str]] = {}
    section = None

    config_content = COUNTRIES_CONFIG_PATH.read_text(encoding="utf-8")
    config_lines = config_content.splitlines()
    for raw_line in config_lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        section_name = _country_config_section(line)
        if section_name:
            section = section_name
            if section != TOP_COUNTRIES_SECTION:
                countries_by_region[section] = []
            continue

        _add_country_to_config(countries_by_region, top_countries, section, line)

    return countries_by_region, top_countries


COUNTRIES_BY_REGION, TOP_COUNTRIES = _build_countries_config()


def _build_country_region_map():
    country_region = {}
    for region, countries in COUNTRIES_BY_REGION.items():
        for country in countries:
            country_region[country] = region
    return country_region


COUNTRY_REGION = _build_country_region_map()


def ordered_countries():
    top_countries = []
    for country in TOP_COUNTRIES:
        if country in COUNTRY_REGION:
            top_countries.append(country)

    top_country_set = set(top_countries)
    remaining_countries = []
    for country in COUNTRY_REGION.keys():
        if country not in top_country_set:
            remaining_countries.append(country)
    remaining_countries.sort()

    countries = list(top_countries)
    countries.extend(remaining_countries)
    return countries


def _build_country_choices():
    country_choices = []
    countries = ordered_countries()
    for country in countries:
        country_choice = (country, country)
        country_choices.append(country_choice)
    return country_choices


COUNTRY_CHOICES = _build_country_choices()


def region_for_country(country):
    return COUNTRY_REGION.get(country, "")


#: The country dropdown's text input, hook for hook: ``country_combobox.js``
#: upgrades it into a filtered listbox over ``ordered_countries()``, and it still
#: accepts a typed country with JavaScript off. Registration, onboarding and the
#: survey country question all render this one widget.
COUNTRY_COMBOBOX_WIDGET_ATTRS = {
    "class": "form-control",
    "autocomplete": "country-name",
    "placeholder": "Start typing your country",
    "data-country-combobox-input": "",
}


def country_combobox_widget():
    from django import forms

    return forms.TextInput(attrs=dict(COUNTRY_COMBOBOX_WIDGET_ATTRS))
