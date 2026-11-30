"""PROTOTYPE LAUNCHER — throwaway.

Opens the driver-filter UI prototype in the default browser. Pass a variant
key (A, B or C) to open it directly, e.g.:

    python docs/prototypes/driver_filters_prototype.py B
"""

from pathlib import Path
import sys
import webbrowser

html = Path(__file__).with_name("driver_filters_prototype.html")
variant = sys.argv[1].upper() if len(sys.argv) > 1 else "A"
url = html.resolve().as_uri() + f"?variant={variant}"
webbrowser.open(url)
print(f"Opened prototype variant {variant}: {url}")
