#!/usr/bin/env python3
import glob
import json
import os
import pty
import select
import sys
import time
from contextlib import asynccontextmanager
from threading import Lock, Thread, Event
from typing import Optional, Union

# Ensure all print statements are immediately flushed to terminal/systemd logs
if hasattr(sys.stdout, "reconfigure"):
	sys.stdout.reconfigure(line_buffering=True)

import paho.mqtt.client as mqtt
import serial
import serial.tools.list_ports
from fastapi import FastAPI, Query
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# MQTT configuration
MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
TOPIC_SET = os.getenv("MQTT_TOPIC_SET", "zigbee2mqtt/room/set")
TOPIC_STATE = os.getenv("MQTT_TOPIC_STATE", "zigbee2mqtt/room")
TOPIC_RESTART = os.getenv("MQTT_TOPIC_RESTART", "zigbee2mqtt/bridge/request/restart")

# Service restart options
SERVICE_RESTART_TARGET = os.getenv("SERVICE_RESTART_TARGET", "zigbee")
SERVICE_RESTART_METHOD = os.getenv("SERVICE_RESTART_METHOD", "all")

# Serial / USB configuration
SERIAL_PORT = os.getenv("SERIAL_PORT", "/dev/ttyACM0")
SERIAL_BAUD = int(os.getenv("SERIAL_BAUD", "115200"))
ENABLE_VIRTUAL_MONITOR = os.getenv("ENABLE_VIRTUAL_MONITOR", "1") == "1"
VIRTUAL_MONITOR_PATH = os.getenv("VIRTUAL_MONITOR_PATH", "/tmp/iot-server-monitor")

# Thread-safe lamp status
lamp_status = {"state": None, "brightness": None}
status_lock = Lock()

# Serial connection state
serial_lock = Lock()
active_serial_conn = {"ser": None, "port": None, "last_command": None, "last_time": None}
virtual_monitor_master_fd: Optional[int] = None
stop_event = Event()

# Background thread handles
mqtt_thread: Optional[Thread] = None
serial_thread: Optional[Thread] = None
vmon_thread: Optional[Thread] = None


# Request / Response models
class PowerRequest(BaseModel):
	power: bool


class BrightnessRequest(BaseModel):
	brightness: float = Field(..., ge=0.0, le=1.0)


class LampStatus(BaseModel):
	connected: bool
	power: Optional[bool] = None
	brightness: Optional[float] = None


class SerialStatus(BaseModel):
	connected: bool
	port: Optional[str] = None
	baud: int
	virtual_monitor_path: Optional[str] = None
	last_command: Optional[str] = None


class SerialCommandRequest(BaseModel):
	command: str


class RestartRequest(BaseModel):
	target: Optional[str] = "zigbee"


# MQTT Helper
def get_mqtt_client():
	try:
		from paho.mqtt.enums import CallbackAPIVersion
		return mqtt.Client(CallbackAPIVersion.VERSION2)
	except (ImportError, AttributeError):
		return mqtt.Client()


def publish_mqtt(payload: Union[dict, str], topic: Optional[str] = None, transition: Optional[float] = None):
	target_topic = topic or TOPIC_SET
	if isinstance(payload, dict):
		if transition is not None:
			payload["transition"] = transition
		msg = json.dumps(payload)
	else:
		msg = str(payload)
	try:
		client = get_mqtt_client()
		client.connect(MQTT_BROKER, MQTT_PORT, 60)
		client.loop_start()
		client.publish(target_topic, msg)
		client.loop_stop()
		client.disconnect()
	except Exception as e:
		print(f"[MQTT] Publish error on topic '{target_topic}': {e}", flush=True)


def on_connect(client, userdata, flags, rc, properties=None):
	print(f"[MQTT] Connected to broker (code: {rc})", flush=True)
	client.subscribe(TOPIC_STATE)


def on_message(client, userdata, msg):
	try:
		data = json.loads(msg.payload.decode())
		with status_lock:
			if "state" in data:
				lamp_status["state"] = data["state"]
			if "brightness" in data:
				lamp_status["brightness"] = data["brightness"]
		print(f"[MQTT] Lamp state updated: {data}", flush=True)
		notify_serial_status()
	except Exception as e:
		print(f"[MQTT] Decode error: {e}", flush=True)


def start_mqtt_client():
	client = get_mqtt_client()
	client.on_connect = on_connect
	client.on_message = on_message
	while not stop_event.is_set():
		try:
			client.connect(MQTT_BROKER, MQTT_PORT, 60)
			client.loop_forever()
		except Exception as e:
			if not stop_event.is_set():
				print(f"[MQTT] Connection failed: {e}. Retrying in 5 seconds...", flush=True)
				time.sleep(5)


# Lamp Action Functions
def format_status_message() -> str:
	with status_lock:
		state = lamp_status.get("state")
		brightness = lamp_status.get("brightness")
	return f"STATUS state={state} brightness={brightness}\n"


def notify_serial_status():
	msg = format_status_message()
	# Write to physical USB serial if connected
	with serial_lock:
		ser = active_serial_conn.get("ser")
		if ser and ser.is_open:
			try:
				ser.write(msg.encode())
				ser.flush()
				print(f"[Serial -> USB] Sent status: {msg.strip()}", flush=True)
			except Exception as e:
				print(f"[Serial] Failed to write status update: {e}", flush=True)

	# Broadcast to virtual monitor PTY
	broadcast_to_virtual_monitor(f"[STATUS] {msg.strip()}\r\n")


def action_set_power(power: bool):
	state = "ON" if power else "OFF"
	publish_mqtt({"state": state, "transition": 0.3})
	with status_lock:
		lamp_status["state"] = state
	notify_serial_status()


def action_toggle_power():
	with status_lock:
		current_state = lamp_status.get("state")
	new_power = (current_state != "ON")
	state = "ON" if new_power else "OFF"
	publish_mqtt({"state": state, "transition": 0.3})
	with status_lock:
		lamp_status["state"] = state
	notify_serial_status()


def action_increase_brightness():
	with status_lock:
		old_brightness = lamp_status.get("brightness")
	if old_brightness is not None:
		new_brightness = min(254, int(old_brightness + (255 / 5)))
	else:
		new_brightness = 254
	publish_mqtt({"state": "ON", "brightness": new_brightness, "transition": 0.3})
	with status_lock:
		lamp_status["state"] = "ON"
		lamp_status["brightness"] = new_brightness
	notify_serial_status()


def action_decrease_brightness():
	with status_lock:
		old_brightness = lamp_status.get("brightness")
	if old_brightness is not None:
		new_brightness = max(1, int(old_brightness - (255 / 5)))
	else:
		new_brightness = 0
	publish_mqtt({"state": "ON", "brightness": new_brightness, "transition": 0.3})
	with status_lock:
		lamp_status["state"] = "ON"
		lamp_status["brightness"] = new_brightness
	notify_serial_status()


def action_set_brightness(brightness_float: float):
	brightness = max(1, min(254, int(brightness_float * 254)))
	publish_mqtt({"state": "ON", "brightness": brightness, "transition": 0.3})
	with status_lock:
		lamp_status["state"] = "ON"
		lamp_status["brightness"] = brightness
	notify_serial_status()


def action_system_reboot():
	print("[System] Reboot requested via 'sudo systemctl reboot'...", flush=True)
	broadcast_to_virtual_monitor("[SYSTEM] Rebooting Rock 3C via sudo systemctl reboot...\r\n")

	def _delayed_reboot():
		time.sleep(1.0)
		import subprocess
		try:
			subprocess.run(["sudo", "systemctl", "reboot"], check=False)
		except Exception as e:
			print(f"[System] Reboot execution error: {e}", flush=True)

	Thread(target=_delayed_reboot, daemon=True, name="System-Reboot").start()


def action_restart_service(target: Optional[str] = None):
	target = (target or SERVICE_RESTART_TARGET).lower()
	if target in ("system", "reboot", "rock"):
		action_system_reboot()
		return

	print(f"[Service] Restart triggered for target '{target}'...", flush=True)
	broadcast_to_virtual_monitor(f"[SERVICE] Restarting service ({target})...\r\n")

	if target in ("zigbee", "all"):
		restart_method = SERVICE_RESTART_METHOD.lower()
		# 1. Native Zigbee2MQTT restart via MQTT bridge request
		if restart_method in ("mqtt", "all", "auto"):
			try:
				publish_mqtt("", topic=TOPIC_RESTART)
				print(f"[Service] Sent MQTT restart command to {TOPIC_RESTART}", flush=True)
			except Exception as e:
				print(f"[Service] MQTT restart error: {e}", flush=True)

		# 2. Restart zigbee2mqtt Docker container asynchronously
		if restart_method in ("docker", "all", "auto"):
			def _restart_docker():
				import subprocess
				try:
					print("[Service] Restarting zigbee2mqtt container via docker...", flush=True)
					broadcast_to_virtual_monitor("[SERVICE] Restarting zigbee2mqtt container via docker...\r\n")
					res = subprocess.run(
						["docker", "restart", "zigbee2mqtt"],
						capture_output=True,
						text=True,
						timeout=30,
					)
					if res.returncode == 0:
						print("[Service] Restarted zigbee2mqtt container via docker", flush=True)
						broadcast_to_virtual_monitor("[SERVICE] Restarted zigbee2mqtt container successfully\r\n")
					else:
						print(f"[Service] docker restart notice: {res.stderr.strip()}", flush=True)
				except Exception as e:
					print(f"[Service] docker restart error: {e}", flush=True)

			Thread(target=_restart_docker, daemon=True, name="Docker-Restart").start()

	if target in ("iot-server", "all"):
		print("[Service] Scheduling restart of iot-server process...", flush=True)

		def _delayed_exit():
			time.sleep(0.5)
			os._exit(0)

		Thread(target=_delayed_exit, daemon=True, name="Process-Restart").start()


# Serial Protocol Command Dispatcher
def process_serial_command(cmd: str, source: str = "Arduino-USB") -> str:
	cmd = cmd.strip()
	if not cmd:
		return ""

	with serial_lock:
		active_serial_conn["last_command"] = cmd
		active_serial_conn["last_time"] = time.time()

	print(f"[{source}] Signal received: '{cmd}'", flush=True)
	cmd_upper = cmd.upper()

	if cmd_upper in ("POWER", "TOGGLE", "POWER_TOGGLE", "P"):
		action_toggle_power()
		with status_lock:
			state = lamp_status.get("state")
		response = f"OK POWER_TOGGLED (state={state})"
	elif cmd_upper in ("ON", "POWER_ON", "1"):
		action_set_power(True)
		response = "OK POWER_ON"
	elif cmd_upper in ("OFF", "POWER_OFF", "0"):
		action_set_power(False)
		response = "OK POWER_OFF"
	elif cmd_upper in ("BRIGHTNESS_UP", "INCREASE_BRIGHTNESS", "BRIGHTNESS+", "+", "UP"):
		action_increase_brightness()
		with status_lock:
			b = lamp_status.get("brightness")
		response = f"OK BRIGHTNESS_INCREASED (brightness={b})"
	elif cmd_upper in ("BRIGHTNESS_DOWN", "DECREASE_BRIGHTNESS", "BRIGHTNESS-", "-", "DOWN"):
		action_decrease_brightness()
		with status_lock:
			b = lamp_status.get("brightness")
		response = f"OK BRIGHTNESS_DECREASED (brightness={b})"
	elif cmd_upper in ("SYSTEM_REBOOT", "SYS_REBOOT", "REBOOT_SYSTEM", "REBOOT_ROCK", "ROCK_REBOOT", "REBOOT"):
		action_system_reboot()
		response = "OK REBOOT"
	elif cmd_upper in ("RESTART", "RESET", "RESTART_SERVICE", "R"):
		action_restart_service()
		response = "OK RESTART"
	elif cmd_upper in ("STATUS", "UPDATE", "GET_STATUS", "?"):
		response = format_status_message().strip()
	elif cmd_upper.startswith("BRIGHTNESS"):
		parts = cmd.split(None, 1)
		if len(parts) > 1:
			try:
				val = float(parts[1])
				if val > 1.0:
					val = val / 254.0
				action_set_brightness(val)
				response = f"OK BRIGHTNESS_SET ({val})"
			except ValueError:
				response = f"ERROR invalid brightness: {parts[1]}"
		else:
			with status_lock:
				b = lamp_status.get("brightness")
			response = f"BRIGHTNESS={b}"
	elif cmd.startswith("{") and cmd.endswith("}"):
		try:
			payload = json.loads(cmd)
			if "power" in payload:
				action_set_power(bool(payload["power"]))
			if "brightness" in payload:
				action_set_brightness(float(payload["brightness"]))
			if "action" in payload:
				act = str(payload["action"]).upper()
				if act in ("POWER", "TOGGLE"):
					action_toggle_power()
				elif act in ("UP", "INCREASE_BRIGHTNESS", "BRIGHTNESS_UP"):
					action_increase_brightness()
				elif act in ("DOWN", "DECREASE_BRIGHTNESS", "BRIGHTNESS_DOWN"):
					action_decrease_brightness()
				elif act in ("REBOOT", "SYSTEM_REBOOT", "SYS_REBOOT"):
					action_system_reboot()
				elif act in ("RESTART", "RESET"):
					action_restart_service()
			response = "OK JSON processed"
		except Exception as e:
			response = f"ERROR JSON: {e}"
	elif cmd_upper.startswith("READY"):
		notify_serial_status()
		response = "OK ARDUINO_READY"
	else:
		response = f"UNKNOWN_COMMAND: {cmd}"

	print(f"[{source}] Response: {response}", flush=True)
	return response


# Virtual Monitor / PTY Manager
def broadcast_to_virtual_monitor(message: str):
	global virtual_monitor_master_fd
	if virtual_monitor_master_fd is not None:
		try:
			_, w, _ = select.select([], [virtual_monitor_master_fd], [], 0)
			if w:
				os.write(virtual_monitor_master_fd, message.encode())
		except Exception:
			pass


def virtual_monitor_worker():
	"""
	Creates a pseudo-terminal (pty) symlinked to VIRTUAL_MONITOR_PATH.
	Allows monitoring serial communication with PlatformIO monitor (`make monitor` or `pio device monitor`)
	and sending interactive test signals directly to the IoT server.
	"""
	global virtual_monitor_master_fd
	try:
		import termios

		master_fd, slave_fd = pty.openpty()
		os.set_blocking(master_fd, False)
		slave_name = os.ttyname(slave_fd)
		virtual_monitor_master_fd = master_fd

		# Disable local ECHO on slave PTY so server output isn't looped back as input
		try:
			attrs = termios.tcgetattr(slave_fd)
			attrs[3] = attrs[3] & ~termios.ECHO
			termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
		except Exception as e:
			print(f"[Virtual Monitor] termios notice: {e}", flush=True)

		# Create / update symlink to slave pty
		try:
			if os.path.islink(VIRTUAL_MONITOR_PATH) or os.path.exists(VIRTUAL_MONITOR_PATH):
				os.remove(VIRTUAL_MONITOR_PATH)
			os.symlink(slave_name, VIRTUAL_MONITOR_PATH)
			print(f"[Virtual Monitor] Available at: {VIRTUAL_MONITOR_PATH} -> {slave_name}", flush=True)
			print(f"[Virtual Monitor] Connect with: pio device monitor -p {VIRTUAL_MONITOR_PATH}", flush=True)
		except Exception as e:
			print(f"[Virtual Monitor] Symlink creation notice: {e} (slave device: {slave_name})", flush=True)

		welcome = (
			"\r\n========================================\r\n"
			" IoT Server - PlatformIO Monitor Bridge\r\n"
			" Commands: POWER, BRIGHTNESS_UP, BRIGHTNESS_DOWN, RESTART, STATUS\r\n"
			" Shortcuts: p, +, -, r, ?\r\n"
			"========================================\r\n"
		)
		os.write(master_fd, welcome.encode())

		input_buffer = ""
		while not stop_event.is_set():
			r, _, _ = select.select([master_fd], [], [], 0.5)
			if master_fd in r:
				try:
					data = os.read(master_fd, 1024).decode(errors="replace")
				except OSError:
					break
				if not data:
					break

				for char in data:
					if char in ("\r", "\n"):
						cmd = input_buffer.strip()
						input_buffer = ""
						if cmd:
							os.write(master_fd, f"\r\n[INPUT] {cmd}\r\n".encode())
							resp = process_serial_command(cmd, source="PlatformIO-Monitor")
							os.write(master_fd, f"[OUTPUT] {resp}\r\n".encode())
					elif char == "\x7f" or char == "\x08":  # Backspace
						if input_buffer:
							input_buffer = input_buffer[:-1]
							os.write(master_fd, b"\b \b")
					else:
						input_buffer += char
						os.write(master_fd, char.encode())
	except Exception as e:
		print(f"[Virtual Monitor] Worker stopped: {e}", flush=True)
	finally:
		if virtual_monitor_master_fd is not None:
			try:
				os.close(virtual_monitor_master_fd)
			except Exception:
				pass
			virtual_monitor_master_fd = None


# Physical USB Serial Worker Thread
def serial_worker():
	last_error_log = 0.0
	while not stop_event.is_set():
		target_port = SERIAL_PORT
		if not os.path.exists(target_port):
			# Auto-detect available ACM or USB serial ports
			candidates = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
			if candidates:
				target_port = candidates[0]

		if not os.path.exists(target_port):
			now = time.time()
			if now - last_error_log > 10.0:
				print(f"[Serial] Waiting for Arduino USB device (target: {SERIAL_PORT})...", flush=True)
				last_error_log = now
			time.sleep(2)
			continue

		try:
			print(f"[Serial] Connecting to Arduino on {target_port} at {SERIAL_BAUD} baud...", flush=True)
			ser = serial.Serial(
				target_port,
				SERIAL_BAUD,
				timeout=0.2,
				write_timeout=1.0,
			)
			# Assert DTR and RTS (critical for Arduino Uno R4 native USB CDC)
			try:
				ser.dtr = True
				ser.rts = True
			except Exception:
				pass

			print(f"[Serial] Connected to {target_port}!", flush=True)

			# Allow board to finish reset boot sequence
			time.sleep(1.5)
			ser.reset_input_buffer()
			ser.reset_output_buffer()

			with serial_lock:
				active_serial_conn["ser"] = ser
				active_serial_conn["port"] = target_port

			# Announce connection and sync initial status
			ser.write(f"CONNECTED\n{format_status_message()}".encode())
			ser.flush()
			broadcast_to_virtual_monitor(f"[USB] Connected to physical Arduino on {target_port}\r\n")

			# Non-blocking stream line accumulator
			rx_buffer = bytearray()

			while not stop_event.is_set():
				try:
					chunk = ser.read(ser.in_waiting or 1)
					if chunk:
						rx_buffer.extend(chunk)
						while b"\n" in rx_buffer:
							line_bytes, rx_buffer = rx_buffer.split(b"\n", 1)
							line = line_bytes.decode(errors="replace").strip("\r\n \t")
							if not line:
								continue

							broadcast_to_virtual_monitor(f"[ARDUINO -> SERVER] {line}\r\n")
							resp = process_serial_command(line, source="Arduino-USB")
							if resp:
								ser.write((resp + "\n").encode())
								ser.flush()
								broadcast_to_virtual_monitor(f"[SERVER -> ARDUINO] {resp}\r\n")
				except (serial.SerialException, OSError) as e:
					print(f"[Serial] Device error on {target_port}: {e}", flush=True)
					broadcast_to_virtual_monitor(f"[USB] Disconnected from {target_port}\r\n")
					break
			ser.close()
		except Exception as e:
			now = time.time()
			if now - last_error_log > 10.0:
				print(f"[Serial] Failed to connect to {target_port}: {e}", flush=True)
				last_error_log = now
			time.sleep(2)
		finally:
			with serial_lock:
				active_serial_conn["ser"] = None
				active_serial_conn["port"] = None


# Application Lifecycle Management
def start_background_services():
	global mqtt_thread, serial_thread, vmon_thread
	stop_event.clear()

	print("[Lifecycle] Starting background services...", flush=True)
	mqtt_thread = Thread(target=start_mqtt_client, daemon=True, name="MQTT-Worker")
	mqtt_thread.start()

	serial_thread = Thread(target=serial_worker, daemon=True, name="Serial-Worker")
	serial_thread.start()

	if ENABLE_VIRTUAL_MONITOR:
		vmon_thread = Thread(target=virtual_monitor_worker, daemon=True, name="VMon-Worker")
		vmon_thread.start()


def stop_background_services():
	print("[Lifecycle] Stopping background services...", flush=True)
	stop_event.set()
	with serial_lock:
		ser = active_serial_conn.get("ser")
		if ser and ser.is_open:
			try:
				ser.close()
			except Exception:
				pass


@asynccontextmanager
async def lifespan(app: FastAPI):
	# Startup: Run background services exactly once in the active worker process
	start_background_services()
	yield
	# Shutdown: Cleanly stop background services and release ports
	stop_background_services()


# FastAPI App
app = FastAPI(
	title="IoT Server",
	description="FastAPI Zigbee IoT Server with USB Serial and HTTP Control",
	lifespan=lifespan,
)


@app.get("/status", response_model=LampStatus)
async def get_status():
	with status_lock:
		state = lamp_status.get("state")
		brightness = lamp_status.get("brightness")
	return LampStatus(
		connected=state is not None,
		power=(state == "ON"),
		brightness=(brightness / 254.0 if brightness is not None else None),
	)


@app.post("/power", response_model=LampStatus)
async def set_power(request: PowerRequest):
	action_set_power(request.power)
	time.sleep(0.2)  # Allow state update to propagate
	return await get_status()


@app.post("/brightness", response_model=LampStatus)
async def set_brightness(request: BrightnessRequest):
	action_set_brightness(request.brightness)
	time.sleep(0.2)
	return await get_status()


@app.get("/increase_brightness", response_model=LampStatus)
async def increase_brightness():
	action_increase_brightness()
	time.sleep(0.2)
	return await get_status()


@app.get("/decrease_brightness", response_model=LampStatus)
async def decrease_brightness():
	action_decrease_brightness()
	time.sleep(0.2)
	return await get_status()


@app.get("/power")
async def toggle_power(form_toggle: int = Query(None)):
	if form_toggle == 1:
		action_toggle_power()
		time.sleep(0.2)
	return RedirectResponse(url="/", status_code=302)


@app.get("/brightness")
async def set_brightness_get(brightness: float = Query(0.5)):
	action_set_brightness(brightness)
	time.sleep(0.2)
	return RedirectResponse(url="/", status_code=302)


@app.post("/restart")
async def restart_service(request: Optional[RestartRequest] = None):
	target = request.target if request else None
	action_restart_service(target=target)
	return {"status": "ok", "message": f"Service restart triggered ({target or SERVICE_RESTART_TARGET})"}


@app.get("/restart")
async def restart_service_get(form_restart: int = Query(None), target: str = Query("zigbee")):
	action_restart_service(target=target)
	if form_restart == 1:
		time.sleep(0.3)
		return RedirectResponse(url="/", status_code=302)
	return {"status": "ok", "message": f"Service restart triggered ({target})"}


@app.post("/reboot")
async def reboot_system():
	action_system_reboot()
	return {"status": "ok", "message": "System reboot triggered (sudo systemctl reboot)"}


@app.get("/reboot")
async def reboot_system_get(form_reboot: int = Query(None)):
	action_system_reboot()
	if form_reboot == 1:
		time.sleep(0.3)
		return RedirectResponse(url="/", status_code=302)
	return {"status": "ok", "message": "System reboot triggered (sudo systemctl reboot)"}


# Serial Management Endpoints
@app.get("/serial/status", response_model=SerialStatus)
async def get_serial_status():
	with serial_lock:
		ser = active_serial_conn.get("ser")
		port = active_serial_conn.get("port")
		last_cmd = active_serial_conn.get("last_command")
		is_connected = ser is not None and ser.is_open

	return SerialStatus(
		connected=is_connected,
		port=port,
		baud=SERIAL_BAUD,
		virtual_monitor_path=VIRTUAL_MONITOR_PATH if ENABLE_VIRTUAL_MONITOR else None,
		last_command=last_cmd,
	)


@app.post("/serial/command")
async def send_serial_command(request: SerialCommandRequest):
	response = process_serial_command(request.command, source="HTTP-API")
	return {"command": request.command, "response": response}


# Mount static web files
app.mount("/", StaticFiles(directory="public", html=True), name="static")


# Run server
if __name__ == "__main__":
	import uvicorn

	# Reload is disabled by default in production; enable with UVICORN_RELOAD=1 if needed
	reload_enabled = os.getenv("UVICORN_RELOAD", "0").lower() in ("1", "true")
	uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=reload_enabled)
