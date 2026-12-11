"""What rtl_433 can say, translated for the program: a catalog of its data fields (units, names), a guess at the kind of
device, and the privacy rules for the ones that are not a sensor's business to publish.

Built from the decoders' own field lists (rtl_433 25.12+: 250+ decoders) plus a generic unit-suffix and
Wireless M-Bus parser so any new or uncommon sensor formats cleanly instead of showing up blank."""
from __future__ import annotations

import math
import re

# (regex of the field name, label, unit, group). Labels are English; the browser translates them.
_FAMILIES: list[tuple[str, str, str, str]] = [
    (r"temperature_(?:\d+_)?C|temp_(?:\d+_)?C", "Temperature", "°C", "temperature"),
    (r"temperature_(?:\d+_)?F|temp_(?:\d+_)?F", "Temperature", "°F", "temperature"),
    (r"setpoint_C|target_C", "Set point", "°C", "temperature"),
    (r"setpoint_F|target_F", "Set point", "°F", "temperature"),
    (r"dew_point_C|dewpoint_C", "Dew point", "°C", "temperature"),
    (r"dew_point_F|dewpoint_F", "Dew point", "°F", "temperature"),
    (r"(?:feels_like|heat_index|wind_chill)_C", "Feels like", "°C", "temperature"),
    (r"(?:feels_like|heat_index|wind_chill)_F", "Feels like", "°F", "temperature"),
    (r"humidity(?:_\d+)?", "Humidity", "%", "humidity"),
    (r"(?:soil_)?moisture(?:_\d+)?", "Soil moisture", "%", "soil"),
    (r"leaf_wetness", "Leaf wetness", "%", "soil"),
    (r"ec_uS_cm", "Conductivity", "µS/cm", "soil"),
    (r"ph", "pH", "", "soil"),
    (r"pressure_hPa", "Pressure", "hPa", "pressure"),
    (r"pressure_mbar", "Pressure", "mbar", "pressure"),
    (r"pressure_kPa", "Pressure", "kPa", "pressure"),
    (r"pressure_PSI|pressure_psi", "Pressure", "psi", "pressure"),
    (r"pressure_bar", "Pressure", "bar", "pressure"),
    (r"pressure_Pa", "Pressure", "Pa", "pressure"),
    (r"pressure_mmHg", "Pressure", "mmHg", "pressure"),
    (r"pressure_inHg", "Pressure", "inHg", "pressure"),
    (r"wind_avg_m_s|wind_speed_m_s", "Wind", "m/s", "wind"),
    (r"wind_avg_km_h|wind_speed_km_h", "Wind", "km/h", "wind"),
    (r"wind_avg_mi_h|wind_speed_mi_h", "Wind", "mph", "wind"),
    (r"wind_avg_kn|wind_speed_kn", "Wind", "kn", "wind"),
    (r"wind_max_m_s|wind_gust_m_s", "Gusts", "m/s", "wind"),
    (r"wind_max_km_h|wind_gust_km_h", "Gusts", "km/h", "wind"),
    (r"wind_max_mi_h|wind_gust_mi_h", "Gusts", "mph", "wind"),
    (r"wind_max_kn|wind_gust_kn", "Gusts", "kn", "wind"),
    (r"wind_dir_deg", "Wind direction", "°", "wind"),
    (r"rain(?:_total)?_mm", "Rain", "mm", "rain"),
    (r"rain(?:_total)?_in", "Rain", "in", "rain"),
    (r"rain_rate_mm_h", "Rain rate", "mm/h", "rain"),
    (r"rain_rate_in_h", "Rain rate", "in/h", "rain"),
    (r"rain_24h_mm", "Rain 24h", "mm", "rain"),
    (r"rain_hour_mm", "Rain 1h", "mm", "rain"),
    (r"light_lux|lux", "Illuminance", "lx", "light"),
    (r"light_klx", "Illuminance", "klx", "light"),
    (r"light_w_m2|solar_radiation|irradiance", "Solar radiation", "W/m²", "light"),
    (r"uvi?|uv_index", "UV index", "", "light"),
    (r"strike_count", "Lightning strikes", "", "lightning"),
    (r"strike_distance(?:_km)?", "Strike distance", "km", "lightning"),
    (r"strike_distance_mi", "Strike distance", "mi", "lightning"),
    (r"depth_cm|level_cm", "Level", "cm", "tank"),
    (r"depth_mm", "Level", "mm", "tank"),
    (r"depth_m", "Level", "m", "tank"),
    (r"depth_in", "Level", "in", "tank"),
    (r"distance_cm", "Distance", "cm", "tank"),
    (r"distance_mm", "Distance", "mm", "tank"),
    (r"distance_m", "Distance", "m", "tank"),
    (r"level_pct|fill_pct", "Fill level", "%", "tank"),
    (r"ullage_cm", "Ullage", "cm", "tank"),
    (r"weight_kg|mass_kg", "Weight", "kg", "other"),
    (r"weight_lb", "Weight", "lb", "other"),
    (r"weight_g", "Weight", "g", "other"),
    (r"pm1_0?_?ug_m3", "PM1", "µg/m³", "air"),
    (r"pm2_5_ug_m3", "PM2.5", "µg/m³", "air"),
    (r"pm4_0?_?ug_m3", "PM4", "µg/m³", "air"),
    (r"pm10_0?_?ug_m3", "PM10", "µg/m³", "air"),
    (r"co2_ppm", "CO₂", "ppm", "air"),
    (r"co_ppm", "CO", "ppm", "air"),
    (r"t?voc_ppb", "VOC", "ppb", "air"),
    (r"t?voc_ug_m3", "VOC", "µg/m³", "air"),
    (r"hcho_ug_m3", "Formaldehyde", "µg/m³", "air"),
    (r"aqi|iaq", "Air quality", "", "air"),
    (r"radon_bq_m3", "Radon", "Bq/m³", "air"),
    (r"noise_dB|sound_dB", "Noise", "dB", "air"),
    (r"power\d*_W", "Power", "W", "energy"),
    (r"power\d*_kW", "Power", "kW", "energy"),
    (r"power\d*_VA|apparent_power_VA", "Apparent power", "VA", "energy"),
    (r"energy_kWh|total_kWh|consumption_kWh", "Energy", "kWh", "energy"),
    (r"energy_Wh", "Energy", "Wh", "energy"),
    (r"voltage\d*_V", "Voltage", "V", "energy"),
    (r"voltage\d*_mV", "Voltage", "mV", "energy"),
    (r"current\d*_A", "Current", "A", "energy"),
    (r"current\d*_mA", "Current", "mA", "energy"),
    (r"freq(?:uency)?_Hz", "Frequency", "Hz", "energy"),
    (r"power_factor", "Power factor", "", "energy"),
    (r"soc_pct|charge_pct", "Charge", "%", "energy"),
    (r"battery_V", "Battery", "V", "battery"),
    (r"battery_mV", "Battery", "mV", "battery"),
    (r"battery_pct", "Battery", "%", "battery"),
    (r"water_m3|volume_m3", "Meter volume", "m³", "meter"),
    (r"water_L|volume_L", "Meter volume", "L", "meter"),
    (r"volume_gal", "Meter volume", "gal", "meter"),
    (r"gas_m3", "Gas", "m³", "meter"),
    (r"gas_ft3", "Gas", "ft³", "meter"),
    (r"heat_kWh", "Heat energy", "kWh", "meter"),
    (r"heat_MWh", "Heat energy", "MWh", "meter"),
    (r"heat_GJ", "Heat energy", "GJ", "meter"),
    (r"flow_rate_m3_h|flow_m3_h", "Flow rate", "m³/h", "meter"),
    (r"flow_rate_L_min", "Flow rate", "L/min", "meter"),
    (r"flow_rate_gpm", "Flow rate", "gpm", "meter"),
    (r"flow_rate_\w+|consumption\w*|meter_reading", "Meter reading", "", "meter"),
]
_FAMILIES_RE = [(re.compile(f"^(?:{p})$"), label, unit, group) for p, label, unit, group in _FAMILIES]

# Generic fallback unit suffixes (longest first so _km_h beats _h, _ug_m3 beats _m3, etc.).
_UNIT_SUFFIXES: tuple[tuple[str, str, str], ...] = (
    ("_ug_m3", "µg/m³", "air"), ("_mg_m3", "mg/m³", "air"), ("_bq_m3", "Bq/m³", "air"),
    ("_m3_min", "m³/min", "meter"), ("_m3_h", "m³/h", "meter"), ("_L_min", "L/min", "meter"), ("_l_min", "L/min", "meter"),
    ("_L_h", "L/h", "meter"), ("_mm_h", "mm/h", "rain"), ("_in_h", "in/h", "rain"),
    ("_km_h", "km/h", "wind"), ("_mi_h", "mph", "wind"), ("_m_s", "m/s", "wind"),
    ("_w_m2", "W/m²", "light"), ("_W_m2", "W/m²", "light"), ("_uS_cm", "µS/cm", "soil"),
    ("_mmHg", "mmHg", "pressure"), ("_inHg", "inHg", "pressure"), ("_mbar", "mbar", "pressure"),
    ("_hPa", "hPa", "pressure"), ("_kPa", "kPa", "pressure"), ("_PSI", "psi", "pressure"), ("_psi", "psi", "pressure"), ("_bar", "bar", "pressure"),
    ("_kWh", "kWh", "energy"), ("_MWh", "MWh", "energy"), ("_Wh", "Wh", "energy"),
    ("_kW", "kW", "energy"), ("_mW", "mW", "energy"), ("_VA", "VA", "energy"), ("_VAR", "VAR", "energy"),
    ("_mV", "mV", "energy"), ("_mA", "mA", "energy"), ("_MHz", "MHz", "other"), ("_kHz", "kHz", "other"), ("_Hz", "Hz", "energy"),
    ("_ppm", "ppm", "air"), ("_ppb", "ppb", "air"), ("_klx", "klx", "light"), ("_lux", "lx", "light"), ("_lx", "lx", "light"),
    ("_dBm", "dBm", "other"), ("_dB", "dB", "other"), ("_pct", "%", "other"), ("_deg", "°", "other"),
    ("_m3", "m³", "meter"), ("_ft3", "ft³", "meter"), ("_gal", "gal", "meter"), ("_gpm", "gpm", "meter"),
    ("_GJ", "GJ", "meter"), ("_MJ", "MJ", "meter"), ("_kJ", "kJ", "meter"),
    ("_km", "km", "other"), ("_cm", "cm", "other"), ("_mm", "mm", "other"), ("_mi", "mi", "other"), ("_in", "in", "other"), ("_ft", "ft", "other"),
    ("_kg", "kg", "other"), ("_lb", "lb", "other"), ("_oz", "oz", "other"),
    ("_mph", "mph", "wind"), ("_kn", "kn", "wind"), ("_min", "min", "other"), ("_hours", "h", "other"), ("_days", "d", "other"),
    ("_C", "°C", "temperature"), ("_F", "°F", "temperature"), ("_K", "K", "temperature"),
    ("_W", "W", "energy"), ("_V", "V", "energy"), ("_A", "A", "energy"), ("_J", "J", "energy"),
    ("_L", "L", "meter"), ("_m", "m", "other"), ("_g", "g", "other"), ("_s", "s", "other"), ("_h", "h", "other"),
)

# Common European EN 13757 3-letter Wireless M-Bus manufacturer codes.
_WMBUS_MFR = {
    "APA": "Apator", "AXI": "Axioma", "BMT": "Bmeters", "DME": "Diehl", "EFE": "Engelmann",
    "ELR": "Elster", "ELV": "Elster", "GAV": "Gavazzi", "HYD": "Diehl/Hydrometer", "INV": "Invensys",
    "IST": "Ista", "ITR": "Itron", "KAM": "Kamstrup", "LSE": "Landis+Gyr", "LUG": "Landis+Gyr",
    "MAD": "Maddalena", "MET": "Metrona", "QDS": "Qundis", "SAP": "Diehl/Sappel", "SEN": "Sensus",
    "SON": "Sontex", "TCH": "Techem", "WEP": "Weptech", "ZEN": "Zenner",
}

_UNIT_NORMALIZE = {
    "C": "°C", "F": "°F", "m3": "m³", "m3/h": "m³/h", "m3/min": "m³/min", "m3/s": "m³/s",
    "uS/cm": "µS/cm", "ug/m3": "µg/m³", "W/m2": "W/m²", "hours": "h", "days": "d", "l": "L", "l/h": "L/h", "l/min": "L/min", "l/s": "L/s",
}

_STRING_VALUE_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µ%/²³][A-Za-z0-9°µ%/²³._-]*)\s*$")

# Status fields that are not numbers (or are state flags) worth a chip (door open, alarm, button...).
STATUS_KEYS = {
    "state", "alarm", "tamper", "motion", "event", "button", "command", "water", "leaking", "leak", "flood",
    "heating", "cooling", "alert", "status", "sensor_type", "closed", "open", "contact", "door", "window",
    "smoke", "fire", "freeze", "frost", "wet", "panic", "sos", "fault", "error", "locked", "valve", "relay",
    "switch", "fan", "pump", "occupancy", "fast_leak", "inflate", "deflate", "moving", "backflow",
    "reverse_flow", "burst", "dry", "meter_type",
}
# Keys that stay in stored JSON fields for inspection, but are protocol metadata rather than sensor measurements.
_SKIP_READING_KEYS = {
    "id", "channel", "battery_ok", "model_reported", "M", "type_string", "C", "CI", "AC", "ST", "CW",
    "data_length", "device", "sensor_id", "house_id", "zone", "dipswitch", "crc", "checksum",
    "packet_type", "frame_type", "message_type", "brand", "flags", "supervision", "heartbeat",
    "battery_low", "low_battery", "tx_interval", "interval", "uptime", "index", "slot",
}
# Technical noise of the decoders: never shown or stored.
TECH = re.compile(r"^(?:flags\d?|data|raw|unknown\d?|counter|seq|sequence|len|payload|msg|msg_type|version|group|repeat|pairing|learn|test|"
                  r"startup|mode|unit|cmd|cmd_id|control|transmit|maybe_battery|display_u|ext_power|radio_clock|PacketCRC|MeterType|"
                  r"impulses|count|rssi|snr|noise|freq\d?|mic|time|model|type|subtype|id|channel|protocol)$")
# Codes of remote controls and key fobs: never stored (somebody's car or garage), whatever the settings say.
SECRET = {"code", "rolling", "fixed", "remote_id", "button_id", "data", "raw", "payload", "key", "serial"}
_REMOTE_MODEL = re.compile(r"remote|keyfob|key fob|car ?key|carremote|security\+|keeloq|hcs[23]00|somfy|nice flor|megacode|regency|"
                           r"doorbell|activlink|elro|byron|garage|rf-tech|dish remote|lightwave|intertechno|fs20|waveman|x10 rf|brennenstuhl|ht680|sc226", re.I)
_METER_MODEL = re.compile(r"ERT-|neptune|m-?bus|wmbus|water meter|flow meter|flowis|badger|orion|gas meter|heat meter|scm|idm|netidm|"
                          r"kamstrup|apator|bmeters|diehl|sappel|techem|ista|qundis|sensus|itron|elster|landis|zenner|sontex|hydrodigit|izar|sharky", re.I)
_SECURITY_MODEL = re.compile(r"contact|door|window|smoke|motion|pir|leak|alarm|security|honeywell|dsc|interlogix|visonic|simplisafe|yale|kerui|chuango|cavius|jasco", re.I)
_WMBUS_MODEL = re.compile(r"m-?bus|wmbus", re.I)

# One physical sensor, two names: Nexus (temperature only) and Rubicson send the same 36-bit frame and differ only in what the last
# byte means (Nexus: humidity, 0 on a thermometer; Rubicson: a CRC). When that byte happens to be a valid Rubicson CRC - about 1
# temperature in 256, e.g. 6.6 and 37.1 degrees for one id - rtl_433's Nexus decoder deliberately steps aside and the reading
# arrives as "Rubicson-Temperature". Without this the sensor would turn into a second device each time it passes such a value.
ALIASES = {"Rubicson-Temperature": "Nexus-T"}

CATEGORIES = ("weather", "thermometer", "tpms", "energy", "meter", "security", "remote", "tank", "soil", "air", "lightning", "other")


def _humanize_key(key: str) -> str:
    """Turn a snake_case rtl_433 or wM-Bus key into a readable short label."""
    k = key
    # Strip wM-Bus storage/tariff suffix like _0, _1 and qualifier prefix.
    prefix = ""
    for pfx, label in (("max_", "Max "), ("min_", "Min "), ("err_", "Err "), ("inst_", "")):
        if k.startswith(pfx):
            prefix = label
            k = k[len(pfx):]
            break
    k = re.sub(r"_\d+$", "", k)
    # Friendly rewrites for common wM-Bus stems.
    wmbus_stems = {
        "energy_wh": "Energy", "energy_j": "Energy", "volume_m3": "Meter volume", "volume_flow": "Flow rate",
        "volume_flow_min": "Flow rate", "volume_flow_s": "Flow rate", "mass_flow": "Mass flow",
        "power_w": "Power", "power_jh": "Power", "temperature_flow": "Flow temperature",
        "temperature_return": "Return temperature", "temperature_diff": "Temp. difference",
        "temperature_ext": "External temperature", "pressure": "Pressure",
        "ontime_h": "On time", "ontime_d": "On time", "opertime_h": "Operating time", "opertime_d": "Operating time",
    }
    if k in wmbus_stems:
        return f"{prefix}{wmbus_stems[k]}".strip()
    words = [w for w in re.split(r"[_\s]+", k) if w]
    if not words:
        return key
    text = " ".join(words)
    text = text[0].upper() + text[1:]
    return f"{prefix}{text}".strip()


def _format_number(val: float | int) -> float | int:
    if isinstance(val, int):
        return val
    if abs(val) >= 10000:
        r = round(val, 1)
    elif abs(val) >= 10:
        r = round(val, 2)
    else:
        r = round(val, 3)
    return int(r) if r == int(r) else r


def _is_sane_value(value: float, unit: str) -> bool:
    """Guard against rtl_433 mis-parsing encrypted/corrupted binary payloads into astronomical numbers."""
    if not math.isfinite(value) or abs(value) > 1e9:
        return False
    if unit == "°C" and not (-100.0 <= value <= 300.0):
        return False
    if unit == "°F" and not (-150.0 <= value <= 600.0):
        return False
    if unit == "%" and not (-5.0 <= value <= 105.0):
        return False
    if unit == "bar" and not (-1.0 <= value <= 1000.0):
        return False
    if unit in ("h", "d") and value < 0:
        return False
    return True


def describe_key(key: str) -> tuple[str, str, str] | None:
    """(label, unit, group) of a data field, or None if it is protocol/metadata noise."""
    for pattern, label, unit, group in _FAMILIES_RE:
        if pattern.match(key):
            n = re.search(r"_(\d+)_", key) or re.search(r"power(\d+)_W", key) or re.search(r"(?:humidity|moisture)_(\d+)$", key)
            if n and label in ("Temperature", "Power", "Humidity", "Soil moisture"):
                return f"{label} {n.group(1)}", unit, group
            return label, unit, group
    if key in _SKIP_READING_KEYS or key in STATUS_KEYS or key in SECRET or TECH.match(key):
        return None
    for suffix, unit, group in _UNIT_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            base = key[:-len(suffix)]
            return _humanize_key(base), unit, group
    return None


def _parse_string_reading(key: str, value: str) -> dict | None:
    """Parse rtl_433 string readings like '0.030 m3/min' or '54.200 C' (used by Wireless-MBus etc.)."""
    m = _STRING_VALUE_RE.match(value)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    unit = _UNIT_NORMALIZE.get(m.group(2), m.group(2))
    if not _is_sane_value(num, unit):
        return None
    label = _humanize_key(key)
    group = "temperature" if unit in ("°C", "°F") else ("energy" if unit in ("W", "kW", "Wh", "kWh", "MWh", "J", "kJ", "MJ", "GJ") else "meter")
    return {"key": key, "label": label, "unit": unit, "value": _format_number(num), "group": group}


# The fields a rule can compare (for the browser): one per distinct label and unit.
_RULE_KEYS = ("temperature_C", "temperature_F", "humidity", "moisture", "pressure_hPa", "pressure_kPa", "pressure_PSI", "wind_avg_km_h", "wind_avg_m_s",
              "wind_max_km_h", "wind_max_m_s", "wind_dir_deg", "rain_mm", "rain_rate_mm_h", "light_lux", "uvi", "strike_count", "depth_cm", "pm2_5_ug_m3",
              "co2_ppm", "power_W", "energy_kWh", "voltage_V", "current_A", "battery_V", "battery_mV", "battery_pct", "setpoint_C")


def metrics() -> list[dict]:
    out, seen = [], set()
    for key in _RULE_KEYS:
        label, unit, group = describe_key(key)
        if (label, unit) not in seen:
            seen.add((label, unit))
            out.append({"key": key, "label": label, "unit": unit, "group": group})
    out.append({"key": "battery_ok", "label": "Battery OK", "unit": "", "group": "battery"})
    return out


def _is_wmbus(model: str, fields: dict) -> bool:
    return bool(_WMBUS_MODEL.search(model)) or ("CI" in fields and "M" in fields)


def _wmbus_payload_state(fields: dict) -> str:
    """'' if standard unencrypted wM-Bus, 'encrypted' if CW sets encryption mode, 'proprietary' if CI is 0xA0-0xAF."""
    cw = fields.get("CW")
    if isinstance(cw, int) and not isinstance(cw, bool) and ((cw >> 8) & 0x0F) != 0:
        return "encrypted"
    ci = fields.get("CI")
    if isinstance(ci, int) and not isinstance(ci, bool) and 0xA0 <= ci <= 0xAF:
        return "proprietary"
    return ""


def category(model: str, fields: dict) -> str:
    keys = set(fields)
    if fields.get("type") == "TPMS" or "TPMS" in model.upper():
        return "tpms"
    if _is_wmbus(model, fields):
        return "meter"
    # A weather sensor also has a "button" (its test-transmit button): a remote is what has no temperature or humidity.
    measures = any(k.startswith(("temperature", "humidity")) for k in keys)
    if (keys & {"button", "command", "rolling", "fixed"} and not measures) or _REMOTE_MODEL.search(model):
        return "remote"
    if keys & {"strike_count"}:
        return "lightning"
    if keys & {"depth_cm", "depth_mm", "depth_m", "depth_in", "distance_cm", "level_cm", "level_pct", "fill_pct", "ullage_cm"}:
        return "tank"
    if _METER_MODEL.search(model) and not keys & {"temperature_C", "temperature_F"}:
        return "meter"
    if any(k.startswith(("power", "energy", "voltage", "current")) for k in keys):
        return "energy"
    if keys & {"pm1_ug_m3", "pm1_0_ug_m3", "pm2_5_ug_m3", "pm10_0_ug_m3", "pm10_ug_m3", "co2_ppm", "co_ppm", "voc_ppb", "tvoc_ppb", "aqi", "iaq", "radon_bq_m3"}:
        return "air"
    if any(k.startswith(("wind_", "rain")) for k in keys) or keys & {"uvi", "uv", "uv_index", "light_lux", "light_klx", "solar_radiation"}:
        return "weather"
    if any(k.startswith(("moisture", "soil_moisture")) for k in keys) or keys & {"leaf_wetness", "ec_uS_cm"}:
        return "soil"
    if keys & {"alarm", "tamper", "motion", "water", "leaking", "leak", "flood", "smoke", "fire", "state", "event", "closed", "open", "contact"} or _SECURITY_MODEL.search(model):
        return "security"
    if any(k.startswith(("temperature", "temp_", "humidity")) for k in keys):
        return "thermometer"
    if any(k.startswith(("consumption", "volume_", "water_", "gas_", "heat_", "flow_")) for k in keys):
        return "meter"
    return "other"


_PRIMARY = {
    "weather": ("temperature_C", "temperature_F", "wind_avg_km_h", "wind_avg_m_s", "rain_mm"),
    "tpms": ("pressure_kPa", "pressure_PSI", "pressure_psi", "pressure_hPa", "pressure_bar"),
    "energy": ("power_W", "power0_W", "power_kW", "energy_kWh", "voltage_V"),
    "meter": ("consumption", "volume_m3", "water_m3", "gas_m3", "heat_kWh", "heat_MWh", "energy_kWh", "flow_rate_m3_h"),
    "tank": ("depth_cm", "level_cm", "level_pct", "fill_pct", "distance_cm"),
    "soil": ("moisture", "soil_moisture"),
    "air": ("pm2_5_ug_m3", "co2_ppm", "aqi", "voc_ppb"),
    "lightning": ("strike_count",),
}


def format_status_item(item: dict) -> str:
    """Human-readable label for a status chip (used in plain-text summaries)."""
    k, v = item.get("key", ""), item.get("value", "")
    if k in ("meter_type", "manufacturer", "meter_status", "billing_date", "serial_no"):
        return str(v)
    if k == "encryption":
        return "Encrypted" if v == "encrypted" else "Manufacturer format (encrypted)"
    return f"{k} {v}".strip()


def format_summary(model: str, device_id, info: dict) -> str:
    who = f"{model}" + (f" #{device_id}" if device_id is not None else "")
    shown = ", ".join((r["label"] + " " if r["label"].split()[0] not in ("Temperature", "Humidity") else "") + f"{r['value']} {r['unit']}".strip() for r in info["readings"][:3])
    if not shown and info["status"]:
        shown = ", ".join(format_status_item(x) for x in info["status"][:3])
    return f"{who}: {shown}" if shown else who


def interpret(model: str, fields: dict) -> dict:
    """category, readings (numeric, with names and units), status chips and the field that stands for the device."""
    cat = category(model, fields)
    wmbus = _is_wmbus(model, fields)
    wmbus_enc = _wmbus_payload_state(fields) if wmbus else ""
    readings: list[dict] = []
    fallback_readings: list[dict] = []

    if not wmbus_enc:
        for key, value in fields.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                if not math.isfinite(value):
                    continue
                info = describe_key(key)
                if info is not None:
                    readings.append({"key": key, "label": info[0], "unit": info[1], "value": round(value, 2) if isinstance(value, float) else value, "group": info[2]})
                elif key not in _SKIP_READING_KEYS and key not in STATUS_KEYS and key not in SECRET and not TECH.match(key):
                    if abs(value) <= 1e9:
                        fallback_readings.append({"key": key, "label": _humanize_key(key), "unit": "", "value": _format_number(value), "group": "other"})
            elif isinstance(value, str) and key not in _SKIP_READING_KEYS and key not in STATUS_KEYS and key not in SECRET and not TECH.match(key):
                parsed = _parse_string_reading(key, value)
                if parsed is not None:
                    readings.append(parsed)
    # Only include unitless fallback numbers if no known/unit-bearing readings were found, so extra decoder numbers don't clutter known sensors.
    if not readings and fallback_readings:
        readings = fallback_readings[:4]

    status: list[dict] = []
    if wmbus:
        if fields.get("type_string"):
            status.append({"key": "meter_type", "value": str(fields["type_string"])})
        if fields.get("M"):
            m = str(fields["M"]).strip().upper()
            status.append({"key": "manufacturer", "value": _WMBUS_MFR.get(m, m)})
        if wmbus_enc:
            status.append({"key": "encryption", "value": wmbus_enc})
    for k, v in fields.items():
        if k in STATUS_KEYS and k not in SECRET and not isinstance(v, (dict, list)):
            status.append({"key": k, "value": v})

    wanted = _PRIMARY.get(cat, ("temperature_C", "temperature_F", "humidity", "moisture"))
    primary = next((k for k in wanted if any(r["key"] == k for r in readings)), readings[0]["key"] if readings else "")
    return {"category": cat, "readings": readings, "status": status, "primary": primary}


def redact(fields: dict) -> dict:
    """What may be stored: never a remote's code, and no decoder noise."""
    return {k: v for k, v in fields.items() if k not in SECRET and not (TECH.match(k) and k not in ("id", "channel"))}
