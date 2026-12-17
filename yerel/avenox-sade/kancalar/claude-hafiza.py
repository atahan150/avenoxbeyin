import sys
from pathlib import Path
sys.path.insert(0,str(Path.home()/'.local/share/avenox-sade/bin'))
try:
    from fihrist import main
    main()
except Exception:
    print('Hafıza fihristi yüklenemedi.',file=sys.stderr)
