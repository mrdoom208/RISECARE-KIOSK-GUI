import time
import threading
import statistics

try:
    from . import settings_store
except ImportError:  # Support running this module directly from hardware/.
    import settings_store

DT = 5
SCK = 6

# One HX711 transaction at a time: the background availability probe and the
# main reading loop share the DATA/CLOCK pins. Measurement paths take this
# without blocking and skip a sample if the bus is busy, so the reading loop
# never stalls.
hw_lock = threading.Lock()


class SensorBusy(RuntimeError):
    """The HX711 pins were being probed; retry the read later."""


try:
    import RPi.GPIO as GPIO
    from hx711 import HX711
    sensor_available = True
except ImportError:
    print("Warning: HX711 or GPIO libraries not available")
    sensor_available = False

if sensor_available:
    GPIO.setmode(GPIO.BCM)
    hx = HX711(dout_pin=DT, pd_sck_pin=SCK)
else:
    hx = None

# Thread from a reset that outlived its timeout, if any.
_hung_reset = None

# HX711 raw counts per kilogram. Weight calibration only needs to capture the
# empty platform offset; the scale's per-kg factor is fixed for this hardware.
CALIBRATION_FACTOR_PER_KG = 28205
calibration_factor = None
empty_offset = None

# Manual advanced-calibration bounds, mirrored by the kiosk API server.
OFFSET_RAW_MIN = -8_388_608  # 24-bit signed HX711 counts
OFFSET_RAW_MAX = 8_388_607
PER_KG_RAW_MIN = 1
PER_KG_RAW_MAX = 10_000_000


def _raw():
    if not hw_lock.acquire(blocking=False):
        raise SensorBusy("HX711 is busy being probed")
    try:
        data = hx.get_raw_data()
    finally:
        hw_lock.release()
    if isinstance(data, list):
        return data[0]
    return data


def probe():
    """Return True when the HX711 answers a reset within the timeout."""
    global sensor_available, _hung_reset

    if _hung_reset is not None and _hung_reset.is_alive():
        # An earlier reset never returned and its thread may still be clocking
        # the pins, so don't start a second one on top of it.
        sensor_available = False
        return False

    if hx is None:
        sensor_available = False
        return False

    result = [None]

    def _reset():
        try:
            result[0] = hx.reset()
        except Exception as e:
            result[0] = e

    hw_lock.acquire()
    try:
        t = threading.Thread(target=_reset, daemon=True)
        t.start()
        t.join(timeout=3.0)
        hung = t.is_alive()
    finally:
        hw_lock.release()

    _hung_reset = t if hung else None
    if hung:
        print("⚠️ LoadCell (HX711) not responding — sensor may not be connected")
        sensor_available = False
        return False
    if isinstance(result[0], Exception):
        print(f"⚠️ LoadCell (HX711) reset failed: {result[0]}")
        sensor_available = False
        return False
    sensor_available = True
    return True


def load_calibration():
    global calibration_factor, empty_offset

    loadcell_data = settings_store.load_settings().get("loadcell", {})
    empty_offset = loadcell_data.get("empty_offset")
    stored_factor = loadcell_data.get("calibration_factor")
    if empty_offset is None:
        print(" No loadcell calibration found. Please calibrate.")
        return
    # The stored factor can be a manual advanced-calibration value; fall back
    # to the hardware default when it is missing or invalid.
    if (isinstance(stored_factor, (int, float)) and not isinstance(stored_factor, bool)
            and PER_KG_RAW_MIN <= float(stored_factor) <= PER_KG_RAW_MAX):
        calibration_factor = round(float(stored_factor))
    else:
        calibration_factor = CALIBRATION_FACTOR_PER_KG
    print(f" Loaded LoadCell Calibration: factor={calibration_factor}, offset={empty_offset}")


def calibrate_tare(stop_event=None):
    global empty_offset

    if not sensor_available and not probe():
        print("Load cell sensor not available")
        return None
    if hx is None:
        print("Load cell sensor not available")
        return None

    print("Taring... Clear the scale.")
    try:
        hw_lock.acquire()
        try:
            hx.reset()
        finally:
            hw_lock.release()
    except Exception as exc:
        print(f"Tare aborted: HX711 reset failed: {exc}")
        return None

    if stop_event:
        if stop_event.wait(1):
            print("Tare cancelled")
            return None
    else:
        time.sleep(1)

    readings = []
    for _ in range(30):
        if stop_event and stop_event.is_set():
            print("Tare cancelled")
            return None
        try:
            value = _raw()
        except Exception as exc:
            # A single failed HX711 transaction must not abort the tare.
            print(f"Tare sample skipped: {exc}")
            value = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            readings.append(value)
        if len(readings) >= 10:
            break
        time.sleep(0.1)

    if len(readings) < 6:
        print(f"Tare aborted: only {len(readings)}/10 clean samples")
        return None
    empty_offset = round(statistics.median(readings))
    print(f"Tare done. Empty reading: {empty_offset}")
    return empty_offset


def _stable_raw(samples=10):
    readings = []
    attempts = 0
    while len(readings) < samples and attempts < samples * 3:
        attempts += 1
        try:
            readings.append(_raw())
        except SensorBusy:
            pass
        time.sleep(0.2)
    if len(readings) < samples:
        print(f"LoadCell read aborted: only {len(readings)}/{samples} clean samples")
        return None

    # Reject isolated HX711 spikes using the median absolute deviation.
    # Unlike trimming a fixed number of high/low values, this keeps valid
    # samples when readings are stable and drops only values far from the pack.
    center = statistics.median(readings)
    deviations = [abs(value - center) for value in readings]
    mad = statistics.median(deviations)
    threshold = max(3.5 * 1.4826 * mad, 1.0)
    clean = [value for value in readings if abs(value - center) <= threshold]
    rejected = len(readings) - len(clean)

    if rejected:
        print(f"Discarded {rejected} noisy load cell reading(s)")
    if len(clean) < max(6, samples - 4):
        print(f"LoadCell read aborted: only {len(clean)}/{samples} stable samples")
        return None

    return sum(clean) / len(clean)


def calibrate_finalize():
    global calibration_factor, empty_offset

    if empty_offset is None:
        print("Calibration not started or no tare reading")
        return None

    calibration_factor = CALIBRATION_FACTOR_PER_KG

    settings_store.update_section("loadcell", {
        "calibration_factor": calibration_factor,
        "empty_offset": empty_offset
    })

    print(f"Saved weight calibration: factor={calibration_factor}, offset={empty_offset}")
    return calibration_factor


def reset_calibration():
    global calibration_factor, empty_offset
    calibration_factor = None
    empty_offset = None
    if settings_store.remove_section("loadcell"):
        print("LoadCell calibration reset")


def save_manual_calibration(value):
    """Apply the raw offset and per-kg counts entered in the kiosk advanced
    calibration. Replaces whatever the last tare produced."""
    global calibration_factor, empty_offset

    if not isinstance(value, dict):
        raise ValueError("Invalid weight calibration")
    offset_raw = value.get("offsetRaw")
    per_kg_raw = value.get("perKgRaw")
    for entry in (offset_raw, per_kg_raw):
        if isinstance(entry, bool) or not isinstance(entry, (int, float)):
            raise ValueError("Invalid weight calibration")
    offset_raw = float(offset_raw)
    per_kg_raw = float(per_kg_raw)
    if not (OFFSET_RAW_MIN <= offset_raw <= OFFSET_RAW_MAX
            and PER_KG_RAW_MIN <= per_kg_raw <= PER_KG_RAW_MAX):
        raise ValueError("Weight calibration out of range")

    empty_offset = round(offset_raw)
    calibration_factor = round(per_kg_raw)
    settings_store.update_section("loadcell", {
        "calibration_factor": calibration_factor,
        "empty_offset": empty_offset,
    })
    print(f"Saved manual weight calibration: factor={calibration_factor}, offset={empty_offset}")
    return {"calibration_factor": calibration_factor, "empty_offset": empty_offset}


def get_weight():
    if calibration_factor is None or empty_offset is None or not sensor_available:
        return None

    try:
        raw = _raw()
    except SensorBusy:
        return None
    weight = (raw - empty_offset) / calibration_factor
    return round(weight, 2)


def get_stable_weight():
    if calibration_factor is None or empty_offset is None or not sensor_available:
        return None

    print("Taking 10 readings for stable weight...")
    try:
        raw = _stable_raw(10)
    except SensorBusy:
        return None
    if raw is None:
        return None
    weight = (raw - empty_offset) / calibration_factor
    return round(weight, 2)


def setup():
    global sensor_available
    if not sensor_available:
        print(" LoadCell sensor not available")
        return False

    print("Initializing LoadCell (HX711)...")
    if not probe():
        return False
    try:
        load_calibration()
    except Exception as e:
        print(f"⚠️ LoadCell calibration load failed: {e}")
    print(" LoadCell initialized")
    return True
