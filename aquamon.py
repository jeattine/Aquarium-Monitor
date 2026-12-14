#!/usr/bin/env python3

# Script to monitor reef aquarium

import sys
import os
import shutil
import time
import math
import smtplib
import statistics
import logging
import socket
import subprocess
import spidev
import signal
import threading
import traceback
import sdnotify
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import timedelta, datetime
from zoneinfo import ZoneInfo, available_timezones
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from collections import deque
from gpiozero import DigitalInputDevice, Button, LED
from luma.core.interface.serial import i2c
from PIL import ImageFont
from luma.oled.device import ssd1306
from luma.core.render import canvas
from smbus2 import SMBus, i2c_msg

# --- HARDWARE I/O MAPPING ---
# MCP3008 Chip 0: Channels 0-7 -> Ports 1-8
# MCP3008 Chip 1: Channels 0-4 -> Ports 9-13 (unused channels 5,6,7)
# OLED: I2C Address 0x3C
# PH-EZO: I2C Address 0x63 (Port 25  BNC connector)
# GPIO 6  (pin 31) used for the system restart/shutdown button
# GPIO 12 (pin 32) is used for maintenance mode switch and feed mode button
# GPIO 13 (pin 33) is used for the system booted LED indicator
# GPIO 24 (pin 18) is used for the remote alarm/mode LED indicator
# GPIO 25 (pin 22) used for pH mid Calibrate button
# GPIO 27 (pin 13) used for pH High Calibrate button
# See Control:digital_map for the digital input GPIO and pin assignments

class Sensor:
    def __init__(self, controller, class_configuration):
        self.controller = controller
        # Initialize very old time
        self.last_sent_alert = datetime.now(ZoneInfo("UTC")) - timedelta(days=365)
        self.test_active = False
        self.alarm_count = 0
        # Set up values from the configuration file
        self.port = class_configuration[1].strip()
        self.nag_level = float(class_configuration[2].strip())
        self.label = class_configuration[3].strip()
        self.conditions = class_configuration[4].strip().split('+')
        self.parameters = class_configuration[5::]


    def read_value(self):
        # Needs to be implemented in the derived classes
        raise NotImplementedError

    def read_value_text(self, value):
        # Needs to be implemented in the derived classes
        raise NotImplementedError

    def read_sensor_and_update(self):
        # Needs to be implemented in the derived classes
        raise NotImplementedError

    def is_port_valid(self):
        # Needs to be implemented in the derived classes
        raise NotImplementedError

    def test(self):
        c = self.controller
        current_value = self.read_value()
        utc_time = datetime.now(ZoneInfo("UTC"))
        if not self.test_active:
            start_delay_window = c.start_time + timedelta(seconds=120)
            if current_value < 0 or start_delay_window > utc_time:
                return current_value
            self.test_active = True
        if c.maintenance_mode or c.feed_mode:
            return current_value
        for condition in self.conditions:
            if ':' in condition:
                time_value = condition.split('?')
                timespan = time_value[0].split('-')
                time_start = timespan[0]
                time_end = timespan[1]
                value = time_value[1].split('-')
            else:
                time_start = ''
                time_end = ''
                value = condition.split('-')
            value_low = float(value[0])
            value_high = float(value[1 if len(value) == 2 else 0])

            # Are we in the indicated time range?
            if not time_start or self.in_time_range(time_start, time_end):
                if current_value < value_low or current_value > value_high:
                    # Set flag that an alarm is active during this round of sampling
                    c.alarm_active = True
                    c.alarm_text = self.label
                    # Read the nag level and timestamp of last email,
                    # If beyond the no-nag window, send the alert email.
                    nag_window = timedelta(hours=self.nag_level)
                    if (self.last_sent_alert + nag_window) < utc_time:
                        c.email_text.append(f'{self.read_label()} Alert!\n')
                        self.last_sent_alert = utc_time
                        # Force a server update prior to sending the alarm
                        c.report_calls = c.server_update_freq / c.sample_time
                        self.alarm_count = self.alarm_count + 1
                        if self.alarm_count == 2:
                            # Reduce the interval
                            self.nag_level = self.nag_level/2
                        c.logger.info(f"{self.read_label()} Alert!")
                elif self.alarm_count:
                    self.alarm_count = 0

        return current_value

    def in_time_range(self, time_start, time_end):
        c = self.controller
        utc_time = datetime.now(ZoneInfo("UTC"))
        now = c.convert_to_local_time(utc_time).time()
        start = datetime.strptime(time_start, "%H:%M").time()
        end = datetime.strptime(time_end, "%H:%M").time()

        if start <= end:
            return start <= now <= end
        else: # Overnights (e.g., 22:00 to 02:00)
            return now >= start or now <= end

    def read_label(self):
        return self.label

    def log(self, value):
        # Let the derived classes optionally maintain a log.
        return ""

class GpioAnalog(Sensor):
    def __init__(self, controller, class_configuration, enable_averaging = True):
        super(GpioAnalog, self).__init__(controller, class_configuration)
        self.averaged_sample = -1.0
        self.enable_averaging = enable_averaging
        self.trim_amount = 8 # Trim 12.5% from top and bottom of sample buffer
        # Create a 16 entry buffer with values spanning the 10 bit A/D converter range
        # Initialize a deque with a fixed maximum length.
        # This replaces manual slicing [1:]
        self.samples = deque(range(0, 1024, 64), maxlen=16)

    def read_value(self):
        return self.averaged_sample

    def read_value_text(self, value):
        return f'{value:5.1f}'

    def read_sensor_and_update(self):
         # Simply append; the oldest value is dropped automatically
        new_val = self.controller.read_analog(int(self.port))
        self.samples.append(new_val)
        # Create a running average. Dump (1/trim_amount) from highest/lowest samples
        if self.enable_averaging:
            temp_samples = sorted(list(self.samples))
            trim_low = int(len(temp_samples)/self.trim_amount)
            trim_high = int(len(temp_samples)) - trim_low
            temp_samples = temp_samples[trim_low:trim_high]

            self.averaged_sample = sum(temp_samples) / len(temp_samples)

    def is_port_valid(self):
        return int(self.port) in self.controller.analog_ports

class GpioDigital(Sensor):
    def __init__(self, controller, class_configuration):
        super(GpioDigital, self).__init__(controller, class_configuration)
        self.snapshot = -1
        self.previous_state = 0
        self.ones_count = self.zeros_count = 0
        self.ones_total = self.zeros_total = 0
        if len(self.parameters) != 2:
            sys.exit(f"Port {self.port}: The Digital Sensor requires two parameters: zero_text, one_text")
        self.value_zero_text = self.parameters[0].strip()
        self.value_one_text = self.parameters[1].strip()

    def read_value(self):
        return self.snapshot

    def read_value_text(self, value):
        if value == 0:
            return self.value_zero_text
        elif value == 1:
            return self.value_one_text
        return 'Not Avail'

    def read_sensor_and_update(self):
        count = self.controller.read_digital(self.port)
        if count == 1:
            if self.previous_state == 0:
                self.previous_state = 1
                self.zeros_count = 0
            self.ones_count += 1
            self.ones_total += 1
        else:
            if self.previous_state == 1:
                self.previous_state = 0
                self.ones_count = 0
            self.zeros_count += 1
            self.zeros_total += 1
        if self.ones_count > self.controller.sample_threshold:
            self.snapshot = 1
        elif self.zeros_count > self.controller.sample_threshold:
            self.snapshot = 0

    def is_port_valid(self):
        return int(self.port) in self.controller.digital_ports

class FloorWetSensor(GpioDigital):
    def __init__(self, controller, class_configuration):
        super(FloorWetSensor, self).__init__(controller, class_configuration)

class TempSensor(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(TempSensor, self).__init__(controller, class_configuration)
        self.current_temp = 0
        self.ema_value = None
        self.alpha = 0.2  # Smoothing factor
        self.samples = deque([500] * 16, maxlen=16)
        if len(self.parameters) != 2:
            sys.exit(f"Port {self.port}: The Temperature Sensor requires two parameters: pad resistor, calibration adjust")
        try:
            self.pad_resistor = float(self.parameters[0].strip())
        except:
            sys.exit(f"Port {self.port}: The Temperature Sensor pad resistor parameter ({self.parameters[0].strip()}) must be a floating point number.")
        try:
            self.calibration = float(self.parameters[1].lstrip())
        except:
            sys.exit(f"Port {self.port}: The Temperature Sensor calibration parameter ({self.parameters[1].strip()}) must be a floating point number.")

        # Check if this instance is the primary water sensor
        self.is_water_sensor = "Water" in self.label

    def log(self, value):
            if self.is_water_sensor:
                # Logging library handles the timestamp and file writing
                return f"Temp:{value:2.1f}"

    def read_sensor_and_update(self):
        # Get trimmed mean from parent (GpioAnalog)
        super().read_sensor_and_update()
        current_trimmed_mean = self.averaged_sample

        # debugging
        #print(f"{self.samples}\n")

        # Apply Exponential Moving Average (EMA) to smooth jitter
        if self.ema_value is None:
            self.ema_value = current_trimmed_mean
        else:
            self.ema_value = (self.alpha * current_trimmed_mean) + (
                (1 - self.alpha) * self.ema_value
            )

        # Calculate Resistance
        if self.ema_value <= 0:
            self.current_temp = 0
            return

        # Vout = Vin * (R_pad / (R_therm + R_pad)) -> Solving for R_therm:
        resistance = ((1024 * self.pad_resistor / self.ema_value) - self.pad_resistor)

        # Steinhart-Hart Equation
        try:
            ln_r = math.log(resistance)
            A, B, C = 1.129148e-3, 2.34125e-4, 8.76741e-8
            temp_k = 1 / (A + B * ln_r + C * math.pow(ln_r, 3))

            # Convert Kelvin to Celsius
            temp_c = temp_k - 273.15
            # Convert to Fahrenheit
            temp_f = (temp_c * 9.0) / 5.0 + 32.0

            # Adjust with calibration offset from config
            self.current_temp = temp_f + self.calibration

            # Update Controller's display variable
            if self.is_water_sensor:
                self.controller.display_temp = self.current_temp

        except (ValueError, ZeroDivisionError):
            self.current_temp = 0

    def read_value(self):
        return self.current_temp

class RandomFlowSensor(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(RandomFlowSensor, self).__init__(controller, class_configuration, False)
        # Set the sample buffer to 128 entries
        self.samples = deque(range(0,1024,16), maxlen=64)

    def read_value(self):
        # Convert the sample data into a standard deviation
        return statistics.stdev(self.samples)

class LightSensor(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(LightSensor, self).__init__(controller, class_configuration)

    def read_value(self):
        light_level = 1023 - self.averaged_sample
        return light_level

class ThreeState(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(ThreeState, self).__init__(controller, class_configuration)
        if len(self.parameters) != 3:
            sys.exit(f"Port {self.port}: The ThreeState Sensor requires three parameters: level1_text, level2_text, level3_text")
        self.low_level_text = self.parameters[0].strip()
        self.mid_level_text = self.parameters[1].strip()
        self.high_level_text = self.parameters[2].strip()
        # Assumes 10K resistor across upper sensor
        self.boundary_high = 768.0
        self.boundary_low = 256.0

    def read_value(self):
        level = self.averaged_sample
        return level
    def read_value_text(self, value):
        if value > self.boundary_high:
            return self.low_level_text
        elif value < self.boundary_low:
            return self.high_level_text
        return self.mid_level_text

class FourState(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(FourState, self).__init__(controller, class_configuration)
        if len(self.parameters) != 4:
            sys.exit(f"Port {self.port}: The FourState Sensor requires four parameters: level1_text, level2_text, level3_text, level4_text")
        self.level1_text = self.parameters[0].strip()
        self.level2_text = self.parameters[1].strip()
        self.level3_text = self.parameters[2].strip()
        self.level4_text = self.parameters[3].strip()
        #   Assumes:
        #   5K across upper sensor
        #   15K across middle sensor
        #   None across lower sensor
        self.boundary1_2 = 172.0
        self.boundary2_3 = 512.0
        self.boundary3_4 = 854.0

    def read_value(self):
        level = self.averaged_sample
        return level
    def read_value_text(self, value):
        if value > self.boundary3_4:
            return self.level4_text
        elif value > self.boundary2_3:
            return self.level3_text
        elif value > self.boundary1_2:
            return self.level2_text
        return self.level1_text

class Battery(GpioAnalog):
    def __init__(self, controller, class_configuration):
        super(Battery, self).__init__(controller, class_configuration)
        # Initialize buffer with a value close to what is expected
        self.samples = deque([910] * 16, maxlen=16)
        if len(self.parameters) != 5:
            sys.exit(f"Port {self.port}: The Battery Sensor requires five parameters: 1st_threshold, good_text, 2nd_threshold, fair_text, bad_text")
        try:
            self.good_fair_threshold = float(self.parameters[0].strip())
        except:
            sys.exit(f"Port {self.port}: The Battery Sensor threshold parameter ({self.parameters[0].strip()}) must be a floating point number.")
        self.good_text = self.parameters[1].strip()
        try:
            self.fair_bad_threshold = float(self.parameters[2].strip())
        except:
            sys.exit(f"Port {self.port}: The Battery Sensor threshold parameter ({self.parameters[2].strip()}) must be a floating point number.")
        self.fair_text = self.parameters[3].strip()
        self.bad_text = self.parameters[4].strip()

        # (+12V battery)--(10K ohm)--(+GPIO input)--(2.8K ohm)--(-battery)--(-GPIO)
        self.voltage_scaling = 68.2 # 0V-15V --> 0V-3.3V --> digital 0-1023

    def read_value(self):
        voltage = self.averaged_sample/self.voltage_scaling
        return voltage

    def read_value_text(self, value):
        if value > self.good_fair_threshold:
            return f"{self.good_text} ({value:2.1f})"
        elif value > self.fair_bad_threshold:
            return f"{self.fair_text} ({value:2.1f})"
        return f"{self.bad_text} ({value:2.1f})"

class Ph(Sensor):
    def __init__(self, controller, class_configuration):
        super(Ph, self).__init__(controller, class_configuration)
        self.current_ph = 6.0
        self.raw_mid = None
        self.raw_high = None
        self.min_max_init(datetime.now(ZoneInfo("UTC")))
        self.day_stamp = 0  # Initialization on first sensor read after timezone is avail
        if len(self.parameters) != 1:
            sys.exit(f"Port {self.port}: The pH Sensor requires one parameter: poll_frequency")
        try:
            self.poll_frequency = int(self.parameters[0].strip())
        except:
            sys.exit(f"Port {self.port}: The pH Sensor poll frequency parameter ({self.parameters[0].strip()}) must be an integer")
        try:
            self.ph_ezo = EzoDevice(controller, self, address=0x63)
        except Exception as e:
            sys.exit(f"Could not create PH monitor thread object. {e}")

    def start_thread(self):
        self.ph_ezo.start()

    def terminate_thread(self):
        self.ph_ezo.running = False
        self.ph_ezo.join(timeout=1)
        if self.ph_ezo.is_alive():
            print("Warning: pH ezo thread did not exit gracefully.")
        else:
            print("pH_ezo thread ended gracefully.")

    def read_sensor_and_update(self):
        c = self.controller
        self.current_ph = self.ph_ezo.get_ph()
        # Do min/max reporting daily
        utc_time = datetime.now(ZoneInfo("UTC"))
        local_time = c.convert_to_local_time(utc_time)
        current_day = local_time.day
        if current_day != self.day_stamp:
            # Start a new max/min period of recording
            self.min_max_init(local_time)
            self.day_stamp = local_time.day

        # Record PH in controller for Display Panel
        c.display_ph = self.current_ph

        if self.test_active and not c.maintenance_mode:
            if self.current_ph > self.max_ph:
                self.max_ph = self.current_ph
                self.max_timestamp = local_time
            if self.current_ph < self.min_ph:
                self.min_ph = self.current_ph
                self.min_timestamp = local_time

    def read_value(self):
        return self.current_ph

    def min_max_init(self, local_time):
        self.max_ph = 4
        self.min_ph = 12
        self.max_timestamp = local_time
        self.min_timestamp = local_time

    def log(self, value):
            # Logging library handles the timestamp and file writing
            return f"pH:{value:2.2f}"

    def read_value_text(self, value):
        # Need to include the mix/max values/timestamps
        min_ts = self.min_timestamp.strftime("%I:%M %p")
        max_ts = self.max_timestamp.strftime("%I:%M %p")
        return f"{value:2.2f}  max:{self.max_ph:3.2f} at {max_ts}  min:{self.min_ph:3.2f} at {min_ts}"

    def is_port_valid(self):
        return int(self.port) in self.controller.i2c_ports

class CalibrationButtons:
    def __init__(self, controller):
        self.ph_sensor = controller.ph_sensor
        self.controller = controller
        self.btn_mid = Button(25, bounce_time=0.1, hold_time=3)
        self.btn_high = Button(27, bounce_time=0.1, hold_time=3)

        self.btn_mid.when_pressed = self._handle_mid_pressed_button
        self.btn_high.when_pressed = self._handle_high_pressed_button
        self.btn_mid.when_held = self._handle_mid_held_button
        self.btn_high.when_held = self._handle_high_held_button
        self.btn_mid.when_released = self._handle_mid_released_button
        self.btn_high.when_released = self._handle_high_released_button

    def _handle_high_pressed_button(self):
        if self.controller.maintenance_mode:
            self.controller.calibrate_text = "Cal HIGH"
            self.controller.set_calibrate_mode()
            with self.controller.i2c_lock:
                self.controller.update_display()

    def _handle_mid_pressed_button(self):
        if self.controller.maintenance_mode:
            self.controller.calibrate_text = "Cal MID"
            self.controller.set_calibrate_mode()
            with self.controller.i2c_lock:
                self.controller.update_display()

    def _handle_high_held_button(self):
        if self.controller.maintenance_mode:
            if self.ph_sensor.ph_ezo.calibrate("high", self.controller.ph_calibrate_high):
                self.controller.calibrate_text = "Success"
            else:
                self.controller.calibrate_text = "Failed"
            with self.controller.i2c_lock:
                self.controller.update_display()
            self.controller.logger.info(f"High calibration {self.controller.calibrate_text}")

    def _handle_mid_held_button(self):
        if self.controller.maintenance_mode:
            if self.ph_sensor.ph_ezo.calibrate("mid", self.controller.ph_calibrate_mid):
                self.controller.calibrate_text = "Success"
            else:
                self.controller.calibrate_text = "Failed"
            with self.controller.i2c_lock:
                self.controller.update_display()
            self.controller.logger.info(f"Mid calibration {self.controller.calibrate_text}")

    def _handle_mid_released_button(self):
        if self.controller.maintenance_mode:
            self.controller.reset_calibrate_mode()

    def _handle_high_released_button(self):
        if self.controller.maintenance_mode:
            result_str = self.ph_sensor.ph_ezo.probe_health()
            if result_str is not None:
                result_list = result_str.split(",")
                self.controller.calibrate_text = f"{result_list[2]}%, {result_list[3]}"
                with self.controller.i2c_lock:
                    self.controller.update_display()
                time.sleep(4)
            self.controller.reset_calibrate_mode()
            self.controller.logger.info(f"Probe {self.controller.calibrate_text}")

class MaintenanceModeButton:
    def __init__(self, controller):
        self.controller = controller
        self.btn_maint = Button(12, pull_up=True, bounce_time=0.1, hold_time=3)
        self.btn_maint.when_held = self.controller.set_maintenance
        self.btn_maint.when_released = self.controller.reset_maintenance

class EzoDevice(threading.Thread):
    def __init__(self, controller, sensor, address):
        super().__init__()
        self.controller = controller
        self.sensor = sensor
        self.address = address
        self.current_ph = 8.0
        self.running = False
        self.lock = threading.Lock()
        self.bus = SMBus(1)

    def run(self):
        c = self.controller
        self.running = True
        while self.running:
            if not c.calibrate_mode:
                self.poll()
            sleep_time = (
                2 if c.maintenance_mode else self.sensor.poll_frequency
            )
            if c.stop_event.wait(sleep_time):
                break

    def poll(self):
        try:

            # Send 'R' command (Read)
            with self.controller.i2c_lock:
                write = i2c_msg.write(self.address, [ord('R')])
                self.bus.i2c_rdwr(write)

            # Wait for EZO processing
            time.sleep(1.1)

            # Read 20 bytes from the EZO
            with self.controller.i2c_lock:
                read = i2c_msg.read(self.address, 20)
                self.bus.i2c_rdwr(read)
            data = list(read)
            # Debug: print(f"Data from PHEZO: {data}")

            # First byte is the response code (1 = Success)
            if data[0] == 1:
                # Filter out the success code and null bytes
                char_list = [chr(x) for x in data[1:] if x != 0]
                ph_str = "".join(char_list).strip()

                with self.lock:
                    self.current_ph = float(ph_str)
            else:
                print(f"PH Ezo returned bad response code: {data[0]}")
        except Exception as e:
            print(f"Error reading PH EZO. {e}")

    def get_ph(self):
        with self.lock:
            return self.current_ph

    def calibrate(self, point, value):
        command_str = f"Cal,{point},{value}"
        # Convert string to list of ASCII bytes
        command_bytes = [ord(char) for char in command_str]
        try:
            with self.controller.i2c_lock:
                write = i2c_msg.write(self.address, command_bytes)
                self.bus.i2c_rdwr(write)
            # Allow time for the hardware to write to EEPROM
            time.sleep(1.2)
            # Read the response to ensure it worked
            with self.controller.i2c_lock:
                read = i2c_msg.read(self.address, 1)
                self.bus.i2c_rdwr(read)
                response  = list(read)
        except Exception as e:
            print(f"Calibration failed with exception {e}")
            return False
        # Return 1 if it worked
        if response[0] == 1:
            return True
        elif response[0] == 2:
            print(f"Calibration failed: Syntax error ({response[0]})")
        elif response[0] == 254:
            print(f"Calibration failed: Still Processing ({response[0]})")
        elif response[0] == 255:
            print(f"Calibration failed: No Data ({response[0]})")
        else:
            print(f"Calibration failed: response code {response[0]}")
        return False

    def probe_health(self):
        command_str = "Slope,?"
        # Convert string to list of ASCII bytes
        command_bytes = [ord(char) for char in command_str]
        try:
            with self.controller.i2c_lock:
                write = i2c_msg.write(self.address, command_bytes)
                self.bus.i2c_rdwr(write)
            time.sleep(0.5)
            # Read the response to ensure it worked
            with self.controller.i2c_lock:
                read = i2c_msg.read(self.address, 25)
                self.bus.i2c_rdwr(read)
                response  = list(read)
        except Exception as e:
            print(f"{command_str} to PHEZO failed with exception {e}")
            return None
        if response[0] == 1:
            # Filter out the success code and null bytes
            char_list = [chr(x) for x in response[1:] if x != 0]
            result_str = "".join(char_list).strip()
            return result_str
        else:
            print(f"Reading pH probe slope failed: response code {response[0]}")
            return None

class CustomRcloneHandler(RotatingFileHandler):
    def __init__(self, filename, maxBytes, backupCount, controller):
        # Initialize the parent RotatingFileHandler
        super().__init__(filename, maxBytes=maxBytes, backupCount=backupCount)
        self.controller = controller

    def doRollover(self):
        # Perform the standard rotation
        # This renames the file to self.baseFilename + ".1"
        super().doRollover()

        source_file = f"{self.baseFilename}.1"

        # Define cloud destination. Decorate file name. Moidfy extension
        utc_now = datetime.now(ZoneInfo("UTC"))
        local_now = self.controller.convert_to_local_time(utc_now)
        timestamp = local_now.strftime("%Y-%m-%d")
        file_base, file_ext = os.path.splitext(self.controller.cloud_log_path)
        dest_file = f"{file_base}_{timestamp}{file_ext}"
        self.controller.sync_to_cloud(source_file, dest_file)

class Control:
    def __init__(self):
        # State flags
        self.connected = False
        self.alarm_active = False
        self.alarm_led_active = False
        self.maintenance_mode = False
        self.maintenance_held = False
        self.feed_mode = False
        self.maintenance_email_sent = False
        self.calibrate_mode = False

        # Values
        self.display_ph = 0.0
        self.display_temp = 0.0
        self.saved_log_size = 0
        self.feed_seconds = 0

        # Lists
        self.my_sensors = []
        self.email_text = []
        self.settings_found = []
        self.settings_unexpected = []
        self.settings_missing = []
        self.sensor_unexpected = []

        # Timestamps
        self.start_time = datetime.now(ZoneInfo("UTC"))
        self.log_hour_stamp = datetime.now(ZoneInfo("UTC")).hour
        self.maintenance_start = None
        self.feed_start = None
        self.maintenance_released = None

        # Strings and Path objects
        self.start_time_str = None
        self.alarm_text = None
        self.cloud_status_path = None
        self.cloud_config_path = None
        self.cloud_log_path = None
        self.calibrate_text = None
        self.local_config_path = Path(__file__).parent / 'config.txt'
        self.local_status_path = Path('/tmp/current.txt')
        self.local_override_path = Path('/tmp/override.txt')
        self.local_log_path = Path('/tmp/aquamon.log')
        self.saved_log_path = Path(__file__).parent / 'logs/aquamon.log'
        font_path = "/usr/share/fonts/truetype/freefont/FreeSans.ttf"

        # List of required environment variables
        required_vars = {
            'me': 'AQUAMON_EMAIL',
            'email_pw': 'AQUAMON_EMAIL_PW'
        }
        # Mapping config keys to Class names
        self.sensor_map = {
            'gpioa': GpioAnalog,
            'gpiod': GpioDigital,
            'temp': TempSensor,
            'rflow': RandomFlowSensor,
            'light': LightSensor,
            'floor': FloorWetSensor,
            '3state': ThreeState,
            '4state' : FourState,
            'battery': Battery,
            'ph': Ph
        }
        # Configurable integer settings
        self.configurable_integers = [
            'server_update_freq',
            'sample_time',
            'maintenance_timeout',
            'feed_timeout',
            'sample_threshold'
        ]

        # Configurable float settings
        self.configurable_floats = [
            'ph_calibrate_mid',
            'ph_calibrate_high'
        ]

        # All required configurable settings
        self.configurable_settings = self.configurable_integers + self.configurable_floats + [
            'smtp',
            'email_subject',
            'cloud_path',
            'cloud_provider',
            'timezone',
            'email_recipients'
        ]

        # Settings allowed to be overridden
        self.allowed_overrides = [
            'ph_calibrate_mid',
            'ph_calibrate_high',
            'server_update_freq',
            'sample_time',
            'email_recipients',
            'maintenance_timeout',
            'feed_timeout',
            'sample_threshold'
        ]

        # Supported cloud providers
        self.cloud_providers = [
            'dropbox',
            'onedrive'
        ]

        # Digital INPUT port, GPIO, pin mapping
        self.digital_map = {
            # Monitor port Number, Raspberry PI BCM(GPIO) Number
            '14': DigitalInputDevice(4,  pull_up=True, bounce_time=0.05), # Raspberry pin 7
            '15': DigitalInputDevice(5,  pull_up=True, bounce_time=0.05), # Raspberry pin 29
            '16': DigitalInputDevice(16, pull_up=True, bounce_time=0.05), # Raspberry pin 36
            '17': DigitalInputDevice(17, pull_up=True, bounce_time=0.05), # Raspberry pin 11
            '18': DigitalInputDevice(18, pull_up=True, bounce_time=0.05), # Raspberry pin 12
            '19': DigitalInputDevice(19, pull_up=True, bounce_time=0.05), # Raspberry pin 35
            '20': DigitalInputDevice(20, pull_up=True, bounce_time=0.05), # Raspberry pin 38
            '21': DigitalInputDevice(21, pull_up=True, bounce_time=0.05), # Raspberry pin 40
            '22': DigitalInputDevice(22, pull_up=True, bounce_time=0.05), # Raspberry pin 15
            '23': DigitalInputDevice(23, pull_up=True, bounce_time=0.05)  # Raspberry pin 16
        }
        # Port 24 (GPIO 24) used as output to the remote status LED
        self.external_led = LED(24)  # Raspberry pin 18, GPIO 24

        # Analog mapping is a sequential map of port numbers to channels
        #    Monitor port number 1-8 ->  maps to MCP3008 chip 1, channels 0-7
        #    Monitor port number 9-13 -> maps to MCP3008 chip 2, channels 0-4
        #    MCP3008 chip 2 channels 5-7 currently not configured

        # Port Type Groupings
        self.analog_ports = list(range(1, 14))
        self.digital_ports = list(range(14, 24))
        self.i2c_ports = [25]

        # Create notifier for the watchdog
        self.notifier = sdnotify.SystemdNotifier()

        self.logger = logging.getLogger("Logger")
        self.logger.setLevel(logging.INFO)

        def log_converter(*args):
            utc = datetime.now(ZoneInfo("UTC"))
            return utc.astimezone(ZoneInfo(self.timezone)).timetuple()

        # Generate a date-time stamped backup file when log reaches 100K
        handler = CustomRcloneHandler(
            self.local_log_path, maxBytes=10**5, backupCount=1, controller=self
        )

        # Standard CSV-like format: Time,Value
        formatter = logging.Formatter('%(asctime)s, %(message)s', datefmt='%Y-%m-%d %H:%M')
        handler.setFormatter(formatter)

        handler.formatter.converter = log_converter
        self.logger.addHandler(handler)

        self.i2c_lock = threading.Lock()

        # Create a stop event
        self.stop_event = threading.Event()

        # Register the SIGTERM handler
        signal.signal(signal.SIGTERM, self.handle_shutdown)

        try:
            self.serial = i2c(port=1, address=0x3C)
            self.display = ssd1306(self.serial)
        except:
            self.display = None
            print("OLED not found, continuing without display.")

        # Make sure required env vars are set and exit immediately if not.
        for attr, env_var in required_vars.items():
            value = os.environ.get(env_var)
            if value is None:
                sys.exit(f"Critical Error: {env_var} is not set.")
            setattr(self, attr, value)

        self.load_config(self.local_config_path)

        print(f"Alerts will be sent to the following recipients: {self.email_recipients}")

        # Initialize the maintenance mode switch
        self.maintenance_btn = MaintenanceModeButton(self)

        # Find the Ph object in the list of initialized sensors
        self.ph_sensor = next((x for x in self.my_sensors if isinstance(x, Ph)), None)
        # Initialize the Calibration buttons
        if self.ph_sensor:
            self.cal_btns = CalibrationButtons(self)
            try:
                # Start the PH monitor thread
                self.ph_sensor.start_thread()
            except Exception as e:
                sys.exit(f"Critical Error: Could not start the PH monitor thread. {e}")

        # Initialize SPI Hardware
        try:
            self.spi1 = spidev.SpiDev()
            self.spi1.open(0, 0) # Chip 1 (CE0)
            self.spi1.max_speed_hz = 500000

            self.spi2 = spidev.SpiDev()
            self.spi2.open(0, 1) # Chip 2 (CE1)
            self.spi2.max_speed_hz = 500000
        except Exception as e:
            sys.exit(f"Critical Error: Could not initialize SPI bus. {e}")

        # FreeSans font path
        self.font_small = ImageFont.truetype(font_path, 12)
        self.font_large = ImageFont.truetype(font_path, 26)
        self.font_medium = ImageFont.truetype(font_path, 18)

        # Initialize starting timeout for maintenance active warning emails
        self.maintenance_delta = self.maintenance_timeout

        # If already switched to maintenance mode during startup, set it.
        if self.maintenance_btn.btn_maint.is_pressed:
            print("Maintenance mode detected during startup!\n")
            self.set_maintenance()

        # Initialize reported calls to force a server update at startup
        self.report_calls = self.server_update_freq / self.sample_time

        # Restore logs into tmp from last system reboot
        self.restore_logs()

        # Log the monitor starting
        self.logger.info("Starting...")

    def load_config(self, filename):
        with open(filename, 'r') as monitor_config:
            for line in monitor_config:
                # Handle configurable configuration settings
                clean_line = line.strip()
                if not clean_line or clean_line.startswith('#'):
                    continue
                if '=' in clean_line:
                    # Handle configurable settings
                    self.parse_setting(clean_line)
                elif ',' in clean_line:
                    # Handle sensor instantiations
                    parts = [p.strip() for p in clean_line.split(',')]
                    sensor_type = parts[0].strip().lower()
                    sensor_validated = False
                    # Check if sensor_type matches one of our known sensor types
                    for key, sensor_class in self.sensor_map.items():
                        if sensor_type == key:
                            self.my_sensors.append(sensor_class(self, parts))
                            sensor_validated = True
                            break
                    if not sensor_validated:
                        self.sensor_unexpected.append(sensor_type)

        if self.settings_unexpected:
            print(f"Warning, unrecognized setting(s) detected and ignored: {self.settings_unexpected}")
        self.settings_missing = list(set(self.configurable_settings) - set(self.settings_found))

        if self.settings_missing:
            sys.exit(f'Missing setting(s) in config.txt file: {self.settings_missing}')

        if self.sensor_unexpected:
            print(f"Warning, unrecognized sensor type(s) detected and ignored: {self.sensor_unexpected}")

        # 1. Check that ports specified in config file are valid for the type of sensor
        # 2. Check that the same port was not specified twice
        # 3. Check that no more than 1 PH sensor is configured (Calibration GPIO limitation)
        port_list = list()
        ph_sensor_port = None
        for sensor in self.my_sensors:
            if not sensor.is_port_valid():
                sys.exit(f'Configuration error. The specified port ({sensor.port}) is not valid for the sensor labeled "{sensor.label}"')
            if sensor.port in port_list:
                sys.exit(f"Configuration error. The specified port ({sensor.port}) was previously assigned to a sensor.")
            port_list.append(sensor.port)
            if isinstance(sensor, Ph):
                if ph_sensor_port is not None:
                    sys.exit(f"Configuration error. Muliple PH sensors configured. Ports:{ph_sensor_port} and {sensor.port}.")
                ph_sensor_port = sensor.port

        # See if a valid timezone was specified. Expecting a valid IANA name
        valid_zones = available_timezones()
        if self.timezone not in valid_zones:
            print(f"Warning: unknown timezone was specified: {self.timezone}. Defaulting to UTC")
            self.timezone = 'UTC'

        # Test for supported cloud providers
        self.cloud_provider = self.cloud_provider.lower()
        if self.cloud_provider not in self.cloud_providers:
            print(f"Warning: unsupported cloud provider: {self.cloud_provider}.")

        # Define external file paths (can't use Path object for cloud locations)
        cloud_path_sanitized = self.cloud_path.strip('/')
        self.cloud_status_path = f"{self.cloud_provider}:{cloud_path_sanitized}/status/current.txt"
        self.cloud_config_path = f"{self.cloud_provider}:{cloud_path_sanitized}/config.txt"
        self.cloud_log_path = f"{self.cloud_provider}:{cloud_path_sanitized}/status/aquamon.log"
        self.cloud_override_path = f"{self.cloud_provider}:{cloud_path_sanitized}/override.txt"

        # Initialize the start time string now that we have the timezone info
        self.start_time_str = self.get_local_timestamp()

        # Look for an override file and apply if needed
        if self.cloud_file_exists(self.cloud_override_path):
            self.load_overrides()

    def load_overrides(self):
        try:
            # We use --quiet to keep the logs clean during normal operation
            subprocess.run(['rclone', 'copyto', self.cloud_override_path, self.local_override_path, '--quiet'], check=True)
            with open(self.local_override_path, 'r') as config_override:
                for line in config_override:
                    # Handle configurable configuration settings
                    clean_line = line.strip()
                    if not clean_line or clean_line.startswith('#'):
                        continue
                    if '=' in clean_line:
                        key, value = line.split('=', 1)
                        if key.strip() in self.allowed_overrides:
                            self.parse_setting(clean_line)
                        else:
                            print(f"Warning, attempt to set a restricted key ({key}) in override file.")
        except Exception as e:
            print(f"Warning: Error processing override file. Exception: {e}")

    def parse_setting(self, line):
        key, value = line.split('=', 1)
        # Use setattr to dynamically assign properties to the class instance
        if key.strip() in self.configurable_integers:
            try:
                value_int = int(value.strip())
            except Exception as error:
                sys.exit(f"Specified value for {key.strip()} must be an integer!")
            setattr(self, key.strip(), value_int)
        elif key.strip() in self.configurable_floats:
            try:
                value_float = float(value.strip())
            except Exception as error:
                sys.exit(f"Specified value for {key.strip()} must be a floating point number!")
            setattr(self, key.strip(), value_float)
        else:
            setattr(self, key.strip(), value.strip())
        if key.strip() in self.configurable_settings:
            self.settings_found.append(key.strip())
        else:
            self.settings_unexpected.append(key.strip())

    def cloud_file_exists(self, remote_path):
        # 'rclone lsjson' returns a JSON list of files.
        # If the file doesn't exist, the file name will not be in the returned list.
        try:
            result = subprocess.run(
                ["rclone", "lsjson", remote_path],
                capture_output=True,
                text=True
            )
        except Exception as e:
            print(f"Error testing for {remote_path}. Exception: {e}")
            result = []
        # Extract the file_name portion of the remote path specification
        file_name = remote_path.rsplit('/', 1)[-1]
        return file_name in result.stdout.strip()

    def convert_to_local_time(self, utc_time):
        local_tz = ZoneInfo(self.timezone)
        local_time = utc_time.astimezone(local_tz)
        return local_time

    def get_local_timestamp(self):
        utc_now = datetime.now(ZoneInfo("UTC"))
        local_now = self.convert_to_local_time(utc_now)
        return local_now.strftime("%A %B %d %I:%M:%S %p")

    def read_analog(self, port_num):
        # Reads raw 0-1023 value from MCP3008 using spidev
        port = int(port_num)

        # Determine which chip and which channel (0-7)
        if port <= 8:
            bus = self.spi1
            channel = port - 1
        else:
            bus = self.spi2
            channel = port - 9  # Ports 9-16 map to channels 0-7 on chip 2

        # Perform SPI transaction
        # [1, (8+channel) << 4, 0] is the standard MCP3008 request pattern
        reply = bus.xfer2([1, (8 + channel) << 4, 0])

        # Construct the 10-bit integer from the 3-byte response
        # (reply[1] & 3) extracts the two 'null/high' bits
        # reply[2] is the remaining 8 bits
        return ((reply[1] & 3) << 8) + reply[2]

    def read_digital(self, port_num):
        label = str(port_num).strip()
        if label in self.digital_map:
            return 0 if self.digital_map[label].is_active else 1
        return 1

    def set_alarm_led(self):
        self.external_led.blink(on_time=0.5, off_time=0.5)

    def set_maintenance_led(self):
        self.alarm_led_active = False
        self.external_led.on()

    def set_feed_led(self):
        self.alarm_led_active = False
        self.external_led.blink(on_time=2.0, off_time=0.5)

    def reset_alarm_led(self):
        self.external_led.off()

    def reset_maintenance_led(self):
        self.external_led.off()

    def reset_feed_led(self):
        self.external_led.off()

    def update_display(self):
        with canvas(self.display) as draw:
            if self.display:
                utc_time = datetime.now(ZoneInfo("UTC"))
                local_time = self.convert_to_local_time(utc_time)
                line1 = f"Time: {local_time.strftime('%H:%M:%S')}"
                draw.text((0, 0), line1, font=self.font_medium, fill="white")
                if self.alarm_led_active and not self.maintenance_mode:
                    line2 = "Alert Active!"
                    line3 = f"{self.alarm_text}"
                    draw.text((0, 20), line2, font=self.font_large, fill="white")
                    draw.text((0, 44), line3, font=self.font_medium, fill="white")
                elif self.calibrate_mode:
                    line2 = self.calibrate_text
                    line3 = f"PH:   {self.display_ph:.2f}"
                    draw.text((0, 20), line2, font=self.font_medium, fill="white")
                    draw.text((0, 42), line3, font=self.font_large, fill="white")
                elif self.maintenance_mode:
                    line2 = "Maintenance"
                    line3 = f"PH:   {self.display_ph:.2f}"
                    draw.text((0, 20), line2, font=self.font_large, fill="white")
                    draw.text((0, 42), line3, font=self.font_large, fill="white")
                elif self.feed_mode:
                    line2 = "Feed Mode"
                    minutes, seconds = divmod(self.feed_seconds, 60)
                    line3 = f"Timer: {minutes:02d}:{seconds:02d}"
                    draw.text((0, 20), line2, font=self.font_large, fill="white")
                    draw.text((0, 42), line3, font=self.font_medium, fill="white")
                else:
                    line2 = f"Temp: {self.display_temp:.1f} F"
                    line3 = f"PH:   {self.display_ph:.2f}"
                    draw.text((0, 20), line2, font=self.font_large, fill="white")
                    draw.text((0, 42), line3, font=self.font_large, fill="white")

    def read_sensors_and_update(self):
        for x in self.my_sensors:
            x.read_sensor_and_update()

    def send_email_alert(self):
        # Build the full email body as a single list/string
        body_parts = ["\n".join(self.email_text)]

        # Add the status file contents if available
        try:
            contents = self.local_status_path.read_text()
            body_parts.append(contents.replace(';', '\n'))
        except FileNotFoundError:
            print("Warning: current.txt not found for email attachment.")

        # Add the link
        body_parts.append(f"{self.cloud_status_path}\n")

        # Combine all parts with line breaks for section separation
        full_body_text = "\n".join(body_parts)

        # Attach a single MIMEText object to outer
        outer = MIMEMultipart()
        outer['Subject'] = self.email_subject
        outer['From'] = self.me
        outer['To'] = self.email_recipients

        outer.attach(MIMEText(full_body_text, 'plain'))

        # Send the email
        try:
            with smtplib.SMTP(self.smtp, 587) as server:
                server.ehlo()
                server.starttls()
                server.login(self.me, self.email_pw)
                server.sendmail(self.me, self.email_recipients.split(','), outer.as_string())
        except Exception as error:
            print(f"Exception={error} Error sending alert!: {msg}")
        # Initialize for next alert
        self.email_text[:] = []

    def test_and_report(self):
        self.report_calls += 1
        sensor_current_values = [sensor.test() for sensor in self.my_sensors]
        # If there was an alarm active after this round of sampling, set the led alarm
        if self.alarm_active:
            self.set_alarm_led()
            self.alarm_led_active = True
            self.alarm_active = False
        else:
            if self.alarm_led_active:
                self.reset_alarm_led()
                self.alarm_led_active = False
        # Test for an extended maintenance mode. May have been left on accidentally
        self.test_long_maintenance_mode()
        # Test for feed timeout
        self.test_feed_timeout()

        if (self.report_calls * self.sample_time) > self.server_update_freq or self.email_text:
            self.report_calls = 0
            self.notifier.notify("WATCHDOG=1")

            status_file_path = self.local_status_path
            utc_now = datetime.now(ZoneInfo("UTC"))
            local_now = self.convert_to_local_time(utc_now)
            cur_date_time =  local_now.strftime("%A %B %d %I:%M:%S %p")
            current_hour = utc_now.hour
            if current_hour != self.log_hour_stamp:
                time_to_log = True
                log_data = []
                self.log_hour_stamp = current_hour
            else:
                time_to_log = False
            with status_file_path.open('w') as status_file:
                status_file.write(f"Sample time: {cur_date_time}\n")
                status_file.write(f"Monitor start time: {self.start_time_str}\n")

                for sensor, current_val in zip(self.my_sensors, sensor_current_values):
                    status_file.write(f"{sensor.read_label()}: {sensor.read_value_text(current_val)}\n")
                    if time_to_log:
                        log_text = sensor.log(current_val)
                        if log_text:
                            log_data.append(log_text)
                status_file.write(f"Alert email list: {self.email_recipients}\n")

            if self.email_text:
                alerts = ", ".join(self.email_text)
                clean_alerts = alerts.replace("\n", "")
                print(f"{cur_date_time}: {clean_alerts}")
                self.send_email_alert()

            self.sync_to_cloud(self.local_status_path, self.cloud_status_path)

            if time_to_log and log_data:
                log_str = ", ".join(log_data)
                self.logger.info(f"{log_str}")
            # Log may have increased in size outside of this flow
            current_log_size = self.local_log_path.stat().st_size
            if self.saved_log_size != current_log_size:
                self.sync_to_cloud(self.local_log_path, self.cloud_log_path)
                self.saved_local_log_size = current_log_size

    def sync_to_cloud(self, local_file, remote_dest):
        try:
            # We use --quiet to keep the logs clean during normal operation
            subprocess.run(
                [
                    'rclone', 'copyto',
                    local_file,
                    remote_dest,
                    '--quiet',
                    '--contimeout', '20s',
                    '--timeout', '30s',
                    '--low-level-retries', '3'
                ],
                capture_output= True,
                check=True)
            # print("Cloud sync successful.") # Uncomment for debugging
        except subprocess.CalledProcessError as e:
            # Internet likely down if we reach here.
            print(f"Cloud Sync to {remote_dest} Failed : {e}")

    def set_maintenance(self):
        if self.feed_mode:
            self.reset_feed_mode()
        self.maintenance_held = True
        self.maintenance_mode = True
        self.set_maintenance_led()
        with self.i2c_lock:
            self.update_display()
        self.maintenance_start = datetime.now(ZoneInfo("UTC"))
        self.logger.info("Maintenance started...")

    def reset_maintenance(self):
        # If the button was held for 'hold_time' seconds, we must now reset maintenance mode
        # Otherwise we assume the feed mode button was pressed, so we set feed mode.
        if self.maintenance_held:
            self.maintenance_held = False # Reset for next time
            self.maintenance_mode = False
            self.reset_maintenance_led()
            # reset any partial PH calibration actions
            self.ph_sensor.raw_mid = None
            self.ph_sensor.raw_high = None
            self.logger.info("...Maintenance ended")
        else:
            utc_time = datetime.now(ZoneInfo("UTC"))
            self.feed_start = utc_time
            feed_window = timedelta(minutes=self.feed_timeout)
            feed_time_remaining = self.feed_start + feed_window - utc_time
            self.feed_seconds = int(feed_time_remaining.total_seconds())
            self.feed_mode = True
            self.set_feed_led()
            with self.i2c_lock:
                self.update_display()
            self.logger.info("Feed mode...")

    def reset_feed_mode(self):
        self.feed_mode = False
        self.reset_feed_led()
        self.logger.info("...Feed mode ended")

    def test_feed_timeout(self):
        if self.feed_mode:
            feed_window = timedelta(minutes=self.feed_timeout)
            utc_time = datetime.now(ZoneInfo("UTC"))
            feed_time_remaining = self.feed_start + feed_window - utc_time
            self.feed_seconds = int(feed_time_remaining.total_seconds())
            if self.feed_seconds < 0:
                self.reset_feed_mode()

    def test_long_maintenance_mode(self):
        maintenance_window = timedelta(minutes=self.maintenance_delta)
        utc_time = datetime.now(ZoneInfo("UTC"))
        if self.maintenance_mode and self.maintenance_start + maintenance_window < utc_time:
            self.email_text.append(f"Warning: maintenance mode active for {self.maintenance_delta} minutes\n")
            self.logger.info(f"Maintenance mode active {self.maintenance_delta} minutes")
            self.maintenance_email_sent = True
            self.maintenance_delta += self.maintenance_timeout
        elif self.maintenance_email_sent and not self.maintenance_mode:
            self.email_text.append("Maintenance mode is no longer active. Alerts re-enabled\n")
            self.maintenance_email_sent = False
            self.maintenance_delta = self.maintenance_timeout

    def set_calibrate_mode(self):
        self.calibrate_mode = True

    def reset_calibrate_mode(self):
        self.calibrate_mode = False

    def restore_logs(self):
        if os.path.exists(self.saved_log_path):
            shutil.copy(self.saved_log_path, self.local_log_path)
            # Clear it so we don't keep restoring old data
            os.remove(self.saved_log_path)

    def handle_shutdown(self, signum, frame):
        print("SIGTERM received. Stopping loop and entering cleanup...")
        self.stop_event.set()

    def cleanup(self):
        # Log that we are terminating
        self.logger.info("Terminating...")

        # Stop event has not been signaled if entered from exception in main loop.
        self.stop_event.set()

        # Clean up hardware resources
        try:
            if hasattr(self, 'spi1'):
                self.spi1.close()
            if hasattr(self, 'spi2'):
                self.spi2.close()
            print("SPI buses closed successfully.")
        except Exception as e:
            print(f"Hardware resource cleanup error during termination: {e}")

        # Cleanup the ph_ezo
        if self.ph_sensor:
            self.ph_sensor.terminate_thread()

        # Clear the OLED
        if self.display:
            self.display.clear()
            self.display.cleanup()

        # /tmp/log.txt file saved by reef_monitor.service if shutdown is in progress

def wait_for_internet(host="8.8.8.8", port=53, timeout=3):
    while True:
        try:
            socket.setdefaulttimeout(timeout)
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect((host, port))
            return
        except OSError:
            print("Waiting for network...")
            time.sleep(5)

def ensure_single_instance(port=65432):
    """Ensures only one instance of the script runs using a local socket."""
    # We create a 'global' variable so the socket isn't garbage collected
    global lock_socket
    lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # We try to bind to a specific local port
        lock_socket.bind(("127.0.0.1", port))
    except socket.error:
        print("--- ERROR: Aquarium Monitor is already running! ---")
        sys.exit(1)

def main():
    print("Starting Aquarium Monitor ...")
    wait_for_internet()
    ensure_single_instance()
    controller = Control()
    controller.notifier.notify("READY=1")
    while True:
        try:
            controller.read_sensors_and_update()
            controller.test_and_report()
            with controller.i2c_lock:
                controller.update_display()
            if controller.stop_event.wait(controller.sample_time):
                break
        except KeyboardInterrupt:
            print("\nUser requested termination. Exiting.")
            break
        except Exception as error:
            print("Unhandled Exception! Exiting")
            print("--- Stack Trace Start ---")
            traceback.print_exc()
            print("--- Stack Trace End ---")
            break
    controller.cleanup()

if __name__ == '__main__':
    main()

