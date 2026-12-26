#!/usr/bin/env python3
"""Click a color to set a light to it over HTTP.

The field shows hue (left to right) and saturation (bottom to top).
The slider below sets the brightness.

Usage:
    export TOKEN=...
    python3 color_picker.py [URL]
"""
import colorsys
import json
import os
import queue
import sys
import threading
import tkinter as tk
import urllib.request

DEFAULT_URL = "http://10.139.139.47:6142/api/lights/esstisch_light/color"
WIDTH, HEIGHT = 720, 360


def send_color(url, token, hex_code):
    """PUT the color and return the server's JSON reply."""
    request = urllib.request.Request(
        url,
        data=json.dumps({"rgb": hex_code}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def color_at(x, y, brightness):
    """Return the "#rrggbb" color at a position in the field."""
    hue = x / (WIDTH - 1)
    saturation = 1 - y / (HEIGHT - 1)
    rgb = colorsys.hsv_to_rgb(hue, saturation, brightness)
    return "#" + "".join(f"{round(c * 255):02x}" for c in rgb)


def main():
    token = os.environ.get("TOKEN")
    if not token:
        sys.exit("Please set the TOKEN environment variable first.")
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL

    root = tk.Tk()
    root.title("Color Picker")
    root.resizable(False, False)

    canvas = tk.Canvas(root, width=WIDTH, height=HEIGHT, highlightthickness=0,
                       cursor="crosshair")
    canvas.pack()
    image = tk.PhotoImage(width=WIDTH, height=HEIGHT)
    canvas.create_image(0, 0, image=image, anchor="nw")

    def draw(_=None):
        """Repaint the field at the slider's brightness, in 4x4 blocks."""
        brightness = slider.get() / 100
        for y in range(0, HEIGHT, 4):
            row = " ".join(color_at(x, y, brightness) for x in range(WIDTH))
            image.put("{" + row + "}", to=(0, y, WIDTH, y + 4))

    slider = tk.Scale(root, from_=0, to=100, orient="horizontal",
                      length=WIDTH - 20, label="Brightness (%)")
    slider.set(100)
    slider.pack()
    slider.config(command=draw)

    status = tk.Label(root, text="Click a color", pady=8)
    status.pack()

    current = None  # the last clicked color

    def print_color():
        if current:
            print(current, flush=True)
        else:
            status.config(text="Click a color first")

    tk.Button(root, text="Tolle Farbe!", command=print_color).pack(pady=(0, 8))

    # Requests run in a background thread so the window never freezes.
    # One thread sends them one at a time, so they arrive in click order.
    pending, results = queue.Queue(), queue.Queue()

    def worker():
        while True:
            hex_code = pending.get()
            while not pending.empty():  # skip to the newest click
                hex_code = pending.get()
            try:
                reply = send_color(url, token, hex_code)
                if reply.get("ok"):
                    results.put(f"{reply.get('id')} set to {hex_code}")
                else:
                    results.put(f"Server reported a problem: {reply}")
            except Exception as error:  # keep the thread alive
                results.put(f"Request failed: {error}")

    def show_results():
        while not results.empty():
            status.config(text=results.get())
        root.after(100, show_results)

    def click(event):
        nonlocal current
        x = min(max(event.x, 0), WIDTH - 1)
        y = min(max(event.y, 0), HEIGHT - 1)
        hex_code = color_at(x, y, slider.get() / 100)
        current = hex_code
        status.config(text=f"Sending {hex_code}...")
        canvas.delete("marker")
        canvas.create_oval(x - 6, y - 6, x + 6, y + 6, width=2, tags="marker")
        pending.put(hex_code)

    canvas.bind("<Button-1>", click)
    threading.Thread(target=worker, daemon=True).start()
    draw()
    show_results()
    root.mainloop()


if __name__ == "__main__":
    main()
    
