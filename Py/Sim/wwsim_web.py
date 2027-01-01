"""Run the unmodified Whirlwind simulator with its scope in a web browser.

    python wwsim_web.py [--port N] <path to Whirlwind repo> <usual wwsim arguments>

Example, from Code-Samples/Blackjack:
    python /path/to/wwsim_web.py ~/Whirlwind-Instruction-Simulator -q bjack.acore
"""
import os
import runpy
import sys

args = sys.argv[1:]
port = 8080
if args[:1] == ["--port"]:
    port, args = int(args[1]), args[2:]
if len(args) < 2:
    sys.exit(__doc__)
py = os.path.join(os.path.expanduser(args[0]), "Py")
sys.path[:0] = [os.path.join(py, d) for d in ("Common", "Sim", "Assembler")]

import wwinfra
from web_crt import WebCrt

WebCrt.port = port
wwinfra.XwinCrt = WebCrt            # the only change: swap the display class
sys.argv = ["wwsim.py"] + args[1:]
runpy.run_path(os.path.join(py, "Sim", "wwsim.py"), run_name="__main__")
