"""service.cec.power service start file. Kodi compiles this file at every start, so it stays
tiny: the service lives in cec_power, which Python imports and caches as bytecode."""
from cec_power import main

main()
