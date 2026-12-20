"""Compatibilidad: si Railway sigue ejecutando `python -m v46bot`, esto arranca main.py."""
import main

if __name__ == "__main__":
    main.run()
