import socket
import sys
import uvicorn

HOST = "127.0.0.1"
PORT = 8000


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


if __name__ == "__main__":
    if _port_in_use(HOST, PORT):
        print(f"Earn Autopilot is ALREADY running at http://{HOST}:{PORT}")
        print("Open that URL in your browser, or click 'Stop' in the top-right bar before starting again.")
        sys.exit(0)
    print(f"Starting Earn Autopilot on http://{HOST}:{PORT} ...")
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)
