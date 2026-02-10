#!/usr/bin/env python3
import time
import threading
import RPi.GPIO as GPIO
import signal
import sys
from datetime import datetime

from improved_max6675 import ThermocoupleSensor
from database_setup import initialize_database, save_sensor_reading, save_calculated_metrics

# ---------------- CONSTANTS ----------------

WATER_SPECIFIC_HEAT = 4.186  # kJ/kg°C
WATER_DENSITY = 1.0  # kg/L

LPG_COST_PER_KG = 100.0
LPG_EFFICIENCY = 0.50
LPG_CALORIFIC_VALUE = 13.9
ELECTRICITY_COST_PER_KWH = 9.0

THERMOCOUPLE_1_PIN = 5
THERMOCOUPLE_2_PIN = 6

FLOW_METER_PIN = 17
THREE_PHASE_METER_PIN = 22

THREE_PHASE_METER_FACTOR = 1000


# ---------------- FLOW METER ----------------

class FlowMeterFrequency:
    def __init__(self, pin, sample_time=5.0):
        self.pin = pin
        self.sample_time = sample_time

        self.pulse_count = 0
        self.last_state = None
        self.current_flow_rate = 0.0
        self.total_volume = 0.0
        self.last_calculation_time = time.time()

        self.running = False
        self.thread = None
        self.lock = threading.Lock()

        GPIO.setup(self.pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        self.last_state = GPIO.input(self.pin)

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._thread)
        self.thread.daemon = True
        self.thread.start()

    def stop(self):
        self.running = False

    def _thread(self):
        pulse_times = []

        while self.running:
            current_state = GPIO.input(self.pin)
            now = time.time()

            if self.last_state == 1 and current_state == 0:
                with self.lock:
                    self.pulse_count += 1
                    pulse_times.append(now)

                    cutoff = now - self.sample_time
                    pulse_times = [t for t in pulse_times if t > cutoff]

                    if len(pulse_times) >= 2:
                        span = pulse_times[-1] - pulse_times[0]
                        freq = (len(pulse_times) - 1) / span if span > 0 else 0
                    else:
                        freq = 0

                    # ---- FIX FLOW DRIFT ----
                    if freq < 1:
                        flow = 0
                    else:
                        flow = (freq + 4) / 10

                    self.current_flow_rate = flow

                    dt = now - self.last_calculation_time
                    if dt > 0:
                        self.total_volume += (flow * dt) / 60
                        self.last_calculation_time = now

            self.last_state = current_state
            time.sleep(0.002)

    def get_readings(self):
        with self.lock:
            return self.current_flow_rate, self.total_volume


# ---------------- POWER METER ----------------

class ContinuousPulseCounter:
    def __init__(self, pin):
        self.pin = pin
        self.pulse_count = 0
        self.last_state = None
        self.last_pulse_time = 0

        self.running = False
        self.lock = threading.Lock()

        GPIO.setup(self.pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        self.last_state = GPIO.input(self.pin)

    def start(self):
        self.running = True
        threading.Thread(target=self._thread, daemon=True).start()

    def stop(self):
        self.running = False

    def _thread(self):
        while self.running:
            state = GPIO.input(self.pin)
            now = time.time()

            if self.last_state == 1 and state == 0:
                if (now - self.last_pulse_time) > 0.03:
                    with self.lock:
                        self.pulse_count += 1
                        self.last_pulse_time = now

            self.last_state = state
            time.sleep(0.0005)

    def get_count(self):
        with self.lock:
            return self.pulse_count


# ---------------- MAIN MONITOR ----------------

class HeatPumpMonitor:

    def __init__(self):

        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)

        initialize_database()

        self.temp_sensor1 = ThermocoupleSensor(THERMOCOUPLE_1_PIN)
        self.temp_sensor2 = ThermocoupleSensor(THERMOCOUPLE_2_PIN)

        self.flow_meter = FlowMeterFrequency(FLOW_METER_PIN)
        self.power_meter = ContinuousPulseCounter(THREE_PHASE_METER_PIN)

        self.last_time = time.time()
        self.last_power_count = 0

        # ENERGY STORAGE
        self.total_thermal_energy = 0
        self.total_electrical_energy = 0
        self.cumulative_savings = 0

        self.last_thermal_power = 0
        self.last_calculation_time = time.time()
        self.last_thermal_energy = 0
        self.last_electrical_energy = 0

    # ---------- SENSOR READING ----------

    def read_sensors(self):

        raw1 = self.temp_sensor1.read_temperature()
        raw2 = self.temp_sensor2.read_temperature()

        temp1 = (raw1 * 2 - 3) if raw1 else None
        temp2 = (raw2 * 2 - 3) if raw2 else None

        flow_rate, flow_total = self.flow_meter.get_readings()

        count = self.power_meter.get_count()
        pulses = count - self.last_power_count

        now = time.time()
        dt = now - self.last_time

        power_total = count / THREE_PHASE_METER_FACTOR
        power_rate = (pulses / dt) * 3600 / THREE_PHASE_METER_FACTOR if dt > 0 else 0

        self.last_power_count = count
        self.last_time = now

        return {
            "temp1": temp1,
            "temp2": temp2,
            "flow_rate": flow_rate,
            "flow_total": flow_total,
            "power_rate": power_rate,
            "power_total": power_total
        }

    # ---------- CALCULATIONS ----------

    def calculate_metrics(self, r):

        if r["temp1"] is None or r["temp2"] is None:
            return None

        now = time.time()
        elapsed_hours = (now - self.last_calculation_time) / 3600

        # Ensure correct direction
        temp_diff = r["temp1"] - r["temp2"]

        # ---- THERMAL POWER ----
        thermal_power = (r["flow_rate"] / 60) * WATER_DENSITY * WATER_SPECIFIC_HEAT * temp_diff

        electrical_power = r["power_rate"]

        # ---- CORRECT ENERGY INTEGRATION ----
        avg_power = (thermal_power + self.last_thermal_power) / 2
        energy_delta = avg_power * elapsed_hours

        self.total_thermal_energy += energy_delta
        self.total_electrical_energy = r["power_total"]

        # ---- SAVINGS ----
        thermal_delta = self.total_thermal_energy - self.last_thermal_energy
        electrical_delta = self.total_electrical_energy - self.last_electrical_energy

        lpg_energy = thermal_delta / LPG_EFFICIENCY
        lpg_kg = lpg_energy / LPG_CALORIFIC_VALUE
        lpg_cost = lpg_kg * LPG_COST_PER_KG

        elec_cost = electrical_delta * ELECTRICITY_COST_PER_KWH
        savings = lpg_cost - elec_cost

        self.cumulative_savings += savings

        # Update last values
        self.last_thermal_power = thermal_power
        self.last_calculation_time = now
        self.last_thermal_energy = self.total_thermal_energy
        self.last_electrical_energy = self.total_electrical_energy

        cop = thermal_power / electrical_power if electrical_power > 0 else 0

        return {
            "thermal_power": thermal_power,
            "electrical_power": electrical_power,
            "cop": cop,
            "savings": savings
        }

    # ---------- MAIN LOOP ----------

    def run(self, interval=60):

        self.power_meter.start()
        time.sleep(0.5)
        self.flow_meter.start()

        try:
            while True:

                r = self.read_sensors()
                m = self.calculate_metrics(r)

                if m:

                    save_sensor_reading(
                        r["temp1"], r["temp2"],
                        r["flow_total"], r["flow_rate"],
                        0, 0,
                        r["power_total"], r["power_rate"]
                    )

                    save_calculated_metrics(
                        m["cop"],
                        m["thermal_power"],
                        m["electrical_power"],
                        self.total_thermal_energy,
                        self.total_electrical_energy,
                        self.cumulative_savings
                    )

                    print(f"\n{datetime.now()}")
                    print(f"Temps: {r['temp1']:.1f} / {r['temp2']:.1f}")
                    print(f"Flow: {r['flow_rate']:.2f} L/min")
                    print(f"Power: {m['electrical_power']:.2f} kW")
                    print(f"COP: {m['cop']:.2f}")
                    print(f"Total Savings: Rs {self.cumulative_savings:.2f}")

                time.sleep(interval)

        except KeyboardInterrupt:
            pass
        finally:
            GPIO.cleanup()


# ---------------- ENTRY ----------------

if __name__ == "__main__":

    monitor = HeatPumpMonitor()
    monitor.run()
