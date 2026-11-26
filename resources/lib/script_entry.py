"""service.cec.power RunScript / Programs start file: gaming mode and speaker wake. It never
starts the service (Kodi does that through service_entry.py)."""
import sys

from cec_common import run_script

run_script(sys.argv)
