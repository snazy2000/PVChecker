import os
import sys
import time

import pv
import requests
import serial
from pv import pvoutput


# Last daily total read from the inverter, as (date, Wh). Kept in memory only.
last_energy_today = None


def require_env(name):
    value = os.getenv(name)
    if not value:
        raise ValueError("Missing required environment variable: " + name)
    return value


def post_state(base_url, token, entity_id, state, attributes):
    response = requests.post(
        base_url + "/api/states/" + entity_id,
        json={"state": str(state), "attributes": attributes},
        headers={"Authorization": "Bearer " + token},
        timeout=20,
    )
    print(response.text)
    response.raise_for_status()


def run_once():
    global last_energy_today

    pv.debug()

    serial_target = os.getenv("SERIAL_PORT", "COM6")

    # Feature flags
    disable_pvoutput = os.getenv("DISABLE_PVOUTPUT", "0") == "1"
    disable_homeassistant = os.getenv("DISABLE_HOMEASSISTANT", "0") == "1"

    # Only require env vars if not disabled
    if not disable_pvoutput:
        pvoutput_api_key = require_env("PVOUTPUT_API_KEY")
        pvoutput_system_id = int(require_env("PVOUTPUT_SYSTEM_ID"))
    if not disable_homeassistant:
        home_assistant_url = require_env("HOME_ASSISTANT_URL").rstrip("/")
        home_assistant_token = require_env("HOME_ASSISTANT_TOKEN")
    home_assistant_entity_id = os.getenv(
        "HOME_ASSISTANT_ENTITY_ID", "sensor.solar_energy")
    home_assistant_power_entity_id = os.getenv(
        "HOME_ASSISTANT_POWER_ENTITY_ID", "sensor.solar_power")

    def send_energy(energy_wh):
        attributes = {
            "unit_of_measurement": "Wh",
            "device_class": "energy",
            "state_class": "total_increasing",
            "friendly_name": "Solar Energy",
        }
        if disable_homeassistant:
            print("[DRY RUN] Would send to Home Assistant entity '%s': %s Wh" %
                  (home_assistant_entity_id, energy_wh))
        else:
            post_state(home_assistant_url, home_assistant_token,
                       home_assistant_entity_id, energy_wh, attributes)

    def send_power(watts):
        attributes = {
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
            "friendly_name": "Solar Power",
        }
        if disable_homeassistant:
            print("[DRY RUN] Would send to Home Assistant entity '%s': %s W" %
                  (home_assistant_power_entity_id, watts))
        else:
            post_state(home_assistant_url, home_assistant_token,
                       home_assistant_power_entity_id, watts, attributes)

    port = serial.serial_for_url(serial_target, timeout=10, write_timeout=5)
    try:
        from pv import cms

        inv = cms.Inverter(port)
        print(inv)
        inv.reset()
        sn = inv.discover()
        if sn is None:
            print("Inverter is not connected.")
            # The inverter switches off at night, so clear the last daytime reading
            send_power(0)
            # Home Assistant forgets posted states when it restarts, so repeat today's total.
            # Never repeat an earlier day's total: it would be counted as today's energy.
            if last_energy_today and last_energy_today[0] == time.strftime("%Y%m%d"):
                send_energy(last_energy_today[1])
            return 1

        ok = inv.register(sn)
        if not ok:
            print("Inverter registration failed.")
            return 1

        print(inv.version())

        param_layout = inv.param_layout()
        parameters = inv.parameters(param_layout)
        for field in parameters:
            print("%-10s: %s" % field)

        status_layout = inv.status_layout()
        status = inv.status(status_layout)
        for field in status:
            print("%-10s: %s" % field)

        print("Preparing data for PVOutput and Home Assistant")
        status = dict(status)
        energy_today_wh = int(status["E-Today"] * 1000)
        print("Energy today (Wh):", energy_today_wh)
        last_energy_today = (time.strftime("%Y%m%d"), energy_today_wh)

        # Home Assistant and PVOutput are independent: a failure of one must not block the other
        ha_ok = True
        try:
            send_energy(energy_today_wh)
            send_power(status["Pac"])
        except requests.RequestException as err:
            ha_ok = False
            print("Home Assistant upload failed: %s" % err)

        # PVOutput
        pvoutput_payload = {
            "date": time.strftime("%Y%m%d"),
            "time": time.strftime("%H:%M"),
                "energy_exp": energy_today_wh,
                "power_exp": status["Pac"],
                "cumulative": True,
        }
        if disable_pvoutput:
            print("[DRY RUN] Would send to PVOutput:", pvoutput_payload)
        else:
            print("Sending to PVOutput")
            conn = pvoutput.Connection(
                pvoutput_api_key, pvoutput_system_id)
            conn.add_status(
                pvoutput_payload["date"],
                pvoutput_payload["time"],
                energy_exp=pvoutput_payload["energy_exp"],
                power_exp=pvoutput_payload["power_exp"],
                cumulative=pvoutput_payload["cumulative"],
            )
            print(conn.get_status())

        return 0 if ha_ok else 1
    except Exception as inst:
        print("Serial connection or upload failed on %s: %s" %
              (serial_target, inst))
        return 1
    finally:
        port.close()


def main():
    interval_seconds = int(os.getenv("RUN_EVERY_SECONDS", "0"))
    if interval_seconds <= 0:
        return run_once()

    print("Running continuously every %d seconds" % interval_seconds)
    while True:
        started = time.time()
        try:
            run_once()
        except Exception as inst:
            print("[ERROR] Unhandled exception in main loop: %s" % inst)
            # Optionally, print stack trace for debugging
            import traceback
            traceback.print_exc()
        elapsed = time.time() - started
        sleep_for = max(0.0, interval_seconds - elapsed)
        if sleep_for:
            time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
