import atexit
import ctypes
import socket
import sys
import uvicorn

HOST = "127.0.0.1"
PORT = 8000

# Official Windows power flags: keep CPU/network awake while letting the screen turn off / lock normally.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_windows_keep_awake(enable: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


if __name__ == "__main__":
    if _port_in_use(HOST, PORT):
        print(f"Earn Autopilot is ALREADY running at http://{HOST}:{PORT}")
        print("Open that URL in your browser, or click 'Stop' in the top-right bar before starting again.")
        sys.exit(0)
    if _set_windows_keep_awake(True):
        atexit.register(_set_windows_keep_awake, False)
        print("Background Keep-Awake ON: screen can lock/turn off normally, bot stays running until you stop or shut down.")
    print(f"Starting Earn Autopilot on http://{HOST}:{PORT} ...")
    try:
        uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)
    finally:
        _set_windows_keep_awake(False)
