"""Start Bobbi on the installed Kodi host."""
from lib.boot_gate import ready

if not ready():
    raise SystemExit(0)

from lib.portable_runtime import main
main()
