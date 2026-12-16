"""Koşu tamamlanınca yalnız sayısal gözlemleri okuyan bağımsız puanlayıcı."""
import json
import sys


if __name__ == '__main__':
    # Cevap anahtarı yalnız koşu sonrası, ayrı ve yalıtılmış yorumlayıcıda.
    expected = [
        [0, 1, 0, 0], [1, 1, 0, 0],
        [0, 0, 1, 0], [0, 0, 1, 0],
        [0, 0, 1, 0], [0, 0, 1, 0],
        [0, 0, 0, 1], [1, 0, 0, 1],
        [0, 1, 0, 0], [1, 0, 1, 0],
    ]
    try:
        rows = json.load(sys.stdin)
        ok = (rows == expected * 2 and all(type(n) is int for row in rows for n in row))
    except (ValueError, TypeError):
        ok = False
    sys.exit(0 if ok else 1)
